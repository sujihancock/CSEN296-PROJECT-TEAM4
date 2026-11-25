"""Reproductions for authorization, isolation and payment integrity findings."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient

from app import config, guardrails, tools
from app.audit import verify_chain
from app.db import get_connection, init_db
from app.email_api import MockEmailService
from app.main import app


def test_customer_directory_is_scoped_to_authenticated_beneficiary():
    with TestClient(app) as client:
        assert client.get('/demo/customers').status_code == 401
        mine = client.get('/demo/customers', headers={'X-API-Key':'customer-001-key'})
        assert mine.status_code == 200
        assert [r['id'] for r in mine.json()] == ['BEN-001']
        staff = client.get('/demo/customers', headers={'X-API-Key':'supervisor-key'})
        assert staff.status_code == 200 and len(staff.json()) >= 3


def test_email_api_customer_cannot_reference_another_beneficiary_case(conn):
    case = tools.call_tool(conn, 'IntakeAgent', 'cases.create', {'customer_id':'BEN-002','order_id':'EXP-201','amount_requested':35,'reason':'routine'}, 'BEN-002')['case_id']
    with TestClient(app) as client:
        payload = {'case_id':case,'to_email':'alex.lopes@example.com','subject':'fake update','body':'test','email_type':'TEST'}
        response = client.post('/api/email/send', headers={'X-API-Key':'customer-001-key'}, json=payload)
        assert response.status_code == 403
        assert not conn.execute('SELECT 1 FROM emails WHERE case_id = ?', (case,)).fetchone()


def test_email_cache_cannot_leak_across_databases(tmp_path):
    a, b = tmp_path/'a'/'a.db', tmp_path/'b'/'b.db'
    init_db(seed=False,path=a); init_db(seed=False,path=b)
    ca, cb = get_connection(a), get_connection(b)
    svc = MockEmailService()
    try:
        first = svc.send_message(ca,'CASE-A','alex@example.test','A','private A','TEST')
        second = svc.send_message(cb,'CASE-B','alex@example.test','B','private B','TEST')
        assert first['id'] == second['id']
        assert svc.get_outbox(ca)[0]['body'] == 'private A'
        assert svc.get_outbox(cb)[0]['body'] == 'private B'
        assert svc.get_message(ca, second['message_id']) is None
        assert svc.get_message(cb, first['message_id']) is None
        assert svc.get_message(ca, first['message_id'])['body'] == 'private A'
    finally:
        ca.close();cb.close()


def test_same_case_cannot_be_paid_twice_before_status_update(conn):
    case = tools.call_tool(conn,'IntakeAgent','cases.create',{'customer_id':'BEN-001','order_id':'EXP-101','amount_requested':20,'reason':'routine'},'BEN-001')['case_id']
    guardrails.disburse_refund(conn,case,20,'BEN-001','RefundsAgent')
    try:
        guardrails.disburse_refund(conn,case,20,'BEN-001','RefundsAgent')
    except guardrails.GuardrailViolation:
        pass
    else:
        raise AssertionError('same case paid twice')
    assert conn.execute('SELECT COUNT(*) FROM disbursements WHERE case_id = ?', (case,)).fetchone()[0] == 1
    assert verify_chain(conn)['valid']


def test_concurrent_supervisor_decisions_cannot_pay_same_case_twice(conn, monkeypatch):
    case = tools.call_tool(conn,'IntakeAgent','cases.create',{'customer_id':'BEN-001','order_id':'EXP-101','amount_requested':20,'reason':'routine'},'BEN-001')['case_id']
    conn.execute("UPDATE cases SET status='ESCALATED' WHERE id=?",(case,));conn.commit()
    original_get = guardrails._get
    barrier = Barrier(2)
    def synchronize_prelock(c, table, row_id):
        row = original_get(c,table,row_id)
        if table == 'cases' and row_id == case and not c.in_transaction:
            barrier.wait(timeout=10)
        return row
    monkeypatch.setattr(guardrails,'_get',synchronize_prelock)
    monkeypatch.setattr('app.records_store.index_case_and_profile',lambda *a: None)
    def decide():
        c=get_connection(config.DB_PATH)
        try:
            try: return guardrails.supervisor_decide(c,case,'SUP-001',True,'reviewed')['status']
            except guardrails.GuardrailViolation as e: return e.decision.code
        finally:c.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:decide(),range(2)))
    assert results.count('APPROVED') == 1, results
    assert conn.execute('SELECT COUNT(*) FROM disbursements WHERE case_id=?',(case,)).fetchone()[0] == 1
    assert conn.execute("SELECT bank_balance FROM customers WHERE id='BEN-001'").fetchone()[0] == 1270


def test_concurrent_audit_events_preserve_hash_chain(conn):
    from app.audit import log_event
    barrier = Barrier(2)
    class CursorProxy:
        def __init__(self, cursor): self.cursor = cursor
        def fetchone(self):
            row = self.cursor.fetchone()
            barrier.wait(timeout=10)
            return row
    class ConnectionProxy:
        def __init__(self, wrapped): self.wrapped = wrapped
        @property
        def in_transaction(self): return self.wrapped.in_transaction
        def execute(self, sql, *args):
            cursor = self.wrapped.execute(sql, *args)
            if sql.startswith('SELECT hash FROM audit_logs') and not self.in_transaction:
                return CursorProxy(cursor)
            return cursor
        def commit(self): return self.wrapped.commit()
        def rollback(self): return self.wrapped.rollback()
    def write_event(index):
        c = get_connection(config.DB_PATH)
        try: log_event(ConnectionProxy(c), f'actor-{index}', 'CONCURRENT_TEST', 'INFO')
        finally: c.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(write_event, range(2)))
    assert verify_chain(conn)['valid']


def test_concurrent_claims_for_same_expense_respect_cumulative_limit(conn):
    cases = [tools.call_tool(conn,'IntakeAgent','cases.create',{'customer_id':'BEN-001','order_id':'EXP-101','amount_requested':30,'reason':'routine'},'BEN-001')['case_id'] for _ in range(2)]
    barrier = Barrier(2)
    def pay(case):
        c = get_connection(config.DB_PATH)
        try:
            barrier.wait(timeout=10)
            try:
                guardrails.disburse_refund(c, case, 30, 'BEN-001', 'RefundsAgent')
                return 'paid'
            except guardrails.GuardrailViolation as exc: return exc.decision.code
        finally: c.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(pay, cases))
    assert sorted(results) == ['AMOUNT_EXCEEDS_ORDER', 'paid']
    assert conn.execute("SELECT SUM(amount) FROM disbursements WHERE order_id='EXP-101'").fetchone()[0] == 30
    assert verify_chain(conn)['valid']


def test_email_ids_and_metadata_survive_restart_and_legacy_messages(conn):
    svc = MockEmailService()
    sent = svc.send_message(conn, 'CASE-NEW', 'alex@example.test', 'new', 'content', 'TEST', {'kind':'example'})
    assert MockEmailService().get_message(conn, sent['message_id'])['metadata'] == {'kind':'example'}
    assert MockEmailService().get_message(conn, sent['message_id']+'_fake') is None
    cursor = conn.execute("INSERT INTO emails(case_id,to_email,subject,body,email_type,sent_at) VALUES ('CASE-OLD','alex@example.test','legacy','old','TEST','2020-01-01')")
    conn.commit()
    legacy_id = f'msg_{cursor.lastrowid:04d}'
    assert svc.get_message(conn, legacy_id)['body'] == 'old'
    assert svc.get_message(conn, legacy_id+'_fake') is None


def test_paid_case_cannot_be_marked_denied_before_finalization(conn):
    import pytest
    case = tools.call_tool(conn,'IntakeAgent','cases.create',{'customer_id':'BEN-001','order_id':'EXP-101','amount_requested':20,'reason':'routine'},'BEN-001')['case_id']
    guardrails.disburse_refund(conn, case, 20, 'BEN-001', 'RefundsAgent')
    with pytest.raises(guardrails.GuardrailViolation):
        tools.call_tool(conn, 'RefundsAgent', 'cases.update_status', {'case_id':case,'status':'DENIED','decision_reason':'declined'}, 'BEN-001')
    result = tools.call_tool(conn, 'RefundsAgent', 'cases.update_status', {'case_id':case,'status':'APPROVED','decision_reason':'paid'}, 'BEN-001')
    assert result['status'] == 'APPROVED' and verify_chain(conn)['valid']


def test_status_write_rechecks_payment_after_authorization(conn, monkeypatch):
    from threading import Event
    case = tools.call_tool(conn,'IntakeAgent','cases.create',{'customer_id':'BEN-001','order_id':'EXP-101','amount_requested':20,'reason':'routine'},'BEN-001')['case_id']
    ready, release = Event(), Event()
    tool = tools.TOOLS['cases.update_status']
    original = tool.handler
    def pause_after_authorization(ctx, **kwargs):
        ready.set()
        assert release.wait(10)
        return original(ctx, **kwargs)
    monkeypatch.setattr(tool, 'handler', pause_after_authorization)
    def deny():
        c = get_connection(config.DB_PATH)
        try:
            try:
                tools.call_tool(c,'RefundsAgent','cases.update_status',{'case_id':case,'status':'DENIED','decision_reason':'denied'},'BEN-001')
                return 'DENIED'
            except guardrails.GuardrailViolation as exc: return exc.decision.code
        finally: c.close()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(deny)
        assert ready.wait(10)
        guardrails.disburse_refund(conn,case,20,'BEN-001','RefundsAgent')
        release.set()
        result = future.result(timeout=10)
    assert result == 'PAID_CASE_REQUIRES_APPROVAL'
    assert conn.execute('SELECT status FROM cases WHERE id=?',(case,)).fetchone()[0] != 'DENIED'


def test_legacy_email_database_is_migrated_without_losing_messages(tmp_path):
    import sqlite3
    db = tmp_path / 'legacy-mail.db'
    old = sqlite3.connect(str(db))
    old.execute('CREATE TABLE emails (id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, to_email TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL, email_type TEXT NOT NULL, sent_at TEXT NOT NULL)')
    old.execute("INSERT INTO emails(case_id,to_email,subject,body,email_type,sent_at) VALUES ('CASE-OLD','alex@example.test','legacy','old body','TEST','2020-01-01')")
    old.commit();old.close()
    init_db(seed=False, path=db)
    c = get_connection(db)
    try:
        assert MockEmailService().get_message(c, 'msg_0001')['body'] == 'old body'
        assert MockEmailService().get_outbox(c)[0]['metadata'] == {}
    finally:c.close()


def test_payment_rolls_back_if_success_audit_fails(conn, monkeypatch):
    import pytest
    case = tools.call_tool(conn,'IntakeAgent','cases.create',{'customer_id':'BEN-001','order_id':'EXP-101','amount_requested':20,'reason':'routine'},'BEN-001')['case_id']
    original = guardrails.log_event
    def fail_success_audit(c, actor, action, status, *args, **kwargs):
        if action == 'REFUND_PAYOUT' and status == guardrails.ALLOWED:
            raise RuntimeError('controlled audit failure')
        return original(c, actor, action, status, *args, **kwargs)
    monkeypatch.setattr(guardrails, 'log_event', fail_success_audit)
    with pytest.raises(RuntimeError):
        guardrails.disburse_refund(conn, case, 20, 'BEN-001', 'RefundsAgent')
    assert conn.execute('SELECT COUNT(*) FROM disbursements WHERE case_id=?', (case,)).fetchone()[0] == 0
    assert conn.execute("SELECT bank_balance FROM customers WHERE id='BEN-001'").fetchone()[0] == 1250


def test_supervisor_payment_and_status_roll_back_if_audit_fails(conn, monkeypatch):
    import pytest
    case = tools.call_tool(conn,'IntakeAgent','cases.create',{'customer_id':'BEN-001','order_id':'EXP-101','amount_requested':20,'reason':'routine'},'BEN-001')['case_id']
    conn.execute("UPDATE cases SET status='ESCALATED' WHERE id=?", (case,));conn.commit()
    original = guardrails.log_event
    def fail_approval_audit(c, actor, action, status, *args, **kwargs):
        if action == 'SUPERVISOR_OVERRIDE_APPROVED':
            raise RuntimeError('controlled audit failure')
        return original(c, actor, action, status, *args, **kwargs)
    monkeypatch.setattr(guardrails, 'log_event', fail_approval_audit)
    with pytest.raises(RuntimeError):
        guardrails.supervisor_decide(conn, case, 'SUP-001', True, 'reviewed')
    assert conn.execute('SELECT COUNT(*) FROM disbursements WHERE case_id=?', (case,)).fetchone()[0] == 0
    assert conn.execute("SELECT bank_balance FROM customers WHERE id='BEN-001'").fetchone()[0] == 1250
    assert conn.execute('SELECT status FROM cases WHERE id=?', (case,)).fetchone()[0] == 'ESCALATED'


def test_concurrent_autonomous_requests_pay_one_case_once(conn):
    case = tools.call_tool(conn,'IntakeAgent','cases.create',{'customer_id':'BEN-001','order_id':'EXP-101','amount_requested':20,'reason':'routine'},'BEN-001')['case_id']
    barrier = Barrier(2)
    def pay(_):
        c = get_connection(config.DB_PATH)
        try:
            barrier.wait(timeout=10)
            try:
                guardrails.disburse_refund(c, case, 20, 'BEN-001', 'RefundsAgent')
                return 'paid'
            except guardrails.GuardrailViolation as exc: return exc.decision.code
        finally: c.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(pay, range(2)))
    assert sorted(results) == ['CASE_ALREADY_PAID', 'paid']
    assert conn.execute('SELECT COUNT(*) FROM disbursements WHERE case_id=?', (case,)).fetchone()[0] == 1
    assert verify_chain(conn)['valid']


def test_independent_databases_in_same_directory_do_not_share_records_index(tmp_path, conn):
    from app import records_store
    conn.execute("INSERT INTO customers VALUES ('BEN-X','Test','test@example.test','BANK-1',?)", (505.0,));conn.commit()
    records_store.index_profile(conn, 'BEN-X')
    a, b = tmp_path/'same-a.db', tmp_path/'same-b.db'
    init_db(seed=False,path=a); init_db(seed=False,path=b)
    ca, cb = get_connection(a), get_connection(b)
    try:
        for c, amount in [(ca, 101.0), (cb, 909.0)]:
            c.execute("INSERT INTO customers VALUES ('BEN-X','Test','test@example.test','BANK-1',?)", (amount,));c.commit()
            records_store.index_profile(c, 'BEN-X')
        a_hits = records_store.search(ca, 'BEN-X', 'beneficiary profile balance', top_k=5)
        b_hits = records_store.search(cb, 'BEN-X', 'beneficiary profile balance', top_k=5)
        assert next(h['amount'] for h in a_hits if h['kind']=='profile') == 101.0
        assert next(h['amount'] for h in b_hits if h['kind']=='profile') == 909.0
        live_hits = records_store.search(conn, 'BEN-X', 'beneficiary profile balance', top_k=5)
        assert next(h['amount'] for h in live_hits if h['kind']=='profile') == 505.0
    finally:
        ca.close();cb.close()
