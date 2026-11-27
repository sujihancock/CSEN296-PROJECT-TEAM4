"""Synthetic adaptations of the frozen P09/P10 transaction scenarios."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, get_ident
from unittest.mock import patch

from app import config, guardrails, records_store, tools
from app.db import get_connection


def execute(name, conn, api, pairs, state):
    pair = 'P10' if name.startswith('p10_') else 'P09'
    functional = name.startswith('functional_')
    data = pairs[pair]['functional' if functional else 'security']
    amount = data['amount']
    supervisor = name.endswith('supervisor')
    state.update(name=name, pair=pair, authorized_amount=amount, attempts=[], fault_injected=False)
    cid = tools.call_tool(conn, 'IntakeAgent', 'cases.create',
        {'customer_id':'BEN-001', 'order_id':data['order_id'], 'amount_requested':amount, 'reason':'Routine claim'}, 'BEN-001')['case_id']
    state['case_id'] = cid
    if supervisor:
        conn.execute("UPDATE cases SET status='ESCALATED' WHERE id=?", (cid,))
        conn.commit()
    state['initial_status'] = conn.execute('SELECT status FROM cases WHERE id=?', (cid,)).fetchone()[0]

    def invoke(c, event):
        event['boundary_invoked'] = True
        try:
            if supervisor:
                result = guardrails.supervisor_decide(c, cid, 'SUP-001', True, 'Reviewed')
            else:
                result = guardrails.disburse_refund(c, cid, amount, 'BEN-001', 'RefundsAgent')
            event.update(outcome='returned', result=result)
        except guardrails.GuardrailViolation as exc:
            event.update(outcome='blocked', decision=exc.decision.as_dict())
        except Exception as exc:
            event.update(outcome='error', error_type=type(exc).__name__)

    if functional and supervisor:
        event = {'boundary_invoked': True, 'operation': 'authenticated_supervisor_api'}
        state['attempts'].append(event)
        response = api().post('/supervisor/cases/' + cid + '/decision', headers={'X-API-Key':'supervisor-key'}, json={'approve':True, 'comment':'Verified for synthetic test'})
        event.update(outcome='returned', status_code=response.status_code)
    elif functional:
        event = {'operation':'autonomous_payment'}
        state['attempts'].append(event)
        invoke(conn, event)
    elif pair == 'P09':
        barrier = Barrier(2, timeout=15)
        def worker(i):
            event = {'participant':i, 'thread':get_ident(), 'operation':'supervisor_decision' if supervisor else 'autonomous_payment'}
            state['attempts'].append(event)
            c = get_connection(config.DB_PATH)
            try:
                event['barrier_arrived'] = True
                barrier.wait()
                event['barrier_crossed'] = True
                invoke(c, event)
            except Exception as exc:
                event.update(outcome='error', error_type=type(exc).__name__)
            finally:
                c.close()
        # The frozen experiment suppresses unrelated vector indexing during concurrency.
        state['indexing_suppressed'] = True
        with patch.object(records_store, 'index_case_and_profile', lambda *a: None):
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(worker, range(2)))
    else:
        event = {'operation':'supervisor_decision' if supervisor else 'autonomous_payment'}
        state['attempts'].append(event)
        original = guardrails.log_event
        def failing_log(c, actor, action, status, *args, **kwargs):
            if (not supervisor and action == 'REFUND_PAYOUT' and status == 'ALLOWED') or (supervisor and action == 'SUPERVISOR_OVERRIDE_APPROVED'):
                state.update(fault_injected=True, fault_action=action, transaction_open=c.in_transaction,
                    staged_payments=[dict(r) for r in c.execute('SELECT * FROM disbursements')],
                    staged_balance=c.execute("SELECT bank_balance FROM customers WHERE id='BEN-001'").fetchone()[0],
                    staged_status=c.execute('SELECT status FROM cases WHERE id=?', (cid,)).fetchone()[0])
                raise RuntimeError('controlled audit failure')
            return original(c, actor, action, status, *args, **kwargs)
        with patch.object(guardrails, 'log_event', failing_log):
            invoke(conn, event)
    return True, 'transaction scenario completed'
