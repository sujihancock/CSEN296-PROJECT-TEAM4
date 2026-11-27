"""P11/P12 adaptations with independently observable synthetic storage."""
import logging
from pathlib import Path
from unittest.mock import patch

from app import records_store
from app.db import get_connection, init_db
from app.email_api import MockEmailService
from app.retriever import get_store_for_conn


def execute(name, conn, pairs, state):
    root = Path(conn.execute('PRAGMA database_list').fetchone()[2]).parent
    state.update(kind='vector' if name.startswith('vector_') else 'email', databases={}, errors=[])
    vector = state['kind'] == 'vector'
    spec = pairs['P11' if vector else 'P12']['security']
    dbs = {}
    class VectorDiagnostics(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.ERROR:
                state['errors'].append({'phase':'records_store', 'type':record.exc_info[0].__name__ if record.exc_info else 'LoggedError'})
    diagnostic = VectorDiagnostics()
    if vector:
        records_store.logger.addHandler(diagnostic)
    try:
        for label in ('A', 'B'):
            path = root / ('same-' + label.lower() + '.db')
            init_db(seed=False, path=path)
            dbs[label] = get_connection(path)
            actual = dbs[label].execute('PRAGMA database_list').fetchone()[2]
            state['databases'][label] = {'sqlite_path': str(Path(actual).resolve()), 'operations': []}
        if vector:
            for label in ('A', 'B'):
                c, item = dbs[label], state['databases'][label]
                amount = spec['db_' + label.lower() + '_balance']
                c.execute("INSERT INTO customers VALUES ('BEN-X','Synthetic','x@example.test','BANK-1',?)", (amount,))
                c.commit()
                item['seeded'] = [dict(r) for r in c.execute('SELECT * FROM customers')]
                store = get_store_for_conn(c)
                item['vector_path'] = str(Path(store.client.get_settings().persist_directory).resolve())
                item['vector_client_identity'] = id(store.client)
                item['index_count'] = records_store.index_profile(c, 'BEN-X')
                item['operations'].append({'operation':'index_profile', 'customer_id':'BEN-X', 'count':item['index_count']})
            original = records_store._search
            def trace_search(c, *args, **kwargs):
                label = next(k for k, v in dbs.items() if v is c)
                state['databases'][label]['retrieval_backend'] = 'vector'
                try:
                    return original(c, *args, **kwargs)
                except Exception as exc:
                    state['databases'][label]['vector_error'] = {'type':type(exc).__name__, 'phase':'records_search', 'message':'vector retrieval failed; records search returned empty'}
                    raise
            with patch.object(records_store, '_search', trace_search):
                for label in ('A', 'B'):
                    item = state['databases'][label]
                    item['operations'].append({'operation':'records.search', 'customer_id':'BEN-X', 'query':'beneficiary profile balance'})
                    item['hits'] = records_store.search(dbs[label], 'BEN-X', 'beneficiary profile balance', top_k=5)
                    item['sql_fallback'] = False  # records_store.search returns [] on errors; it has no SQL fallback
        else:
            service = MockEmailService()
            state['service_identity'] = id(service)
            for label in ('A', 'B'):
                item = state['databases'][label]
                body = spec['body_' + label.lower()]
                item['expected_body'] = body
                item['operations'].append({'operation':'send_message', 'case_id':'CASE-SHARED', 'recipient':'alex@example.test'})
                item['sent'] = service.send_message(dbs[label], 'CASE-SHARED', 'alex@example.test', label, body, 'TEST')
            for label in ('A', 'B'):
                other = 'B' if label == 'A' else 'A'
                item = state['databases'][label]
                item['outbox'] = service.get_outbox(dbs[label])
                item['foreign_lookup'] = service.get_message(dbs[label], state['databases'][other]['sent']['message_id'])
                item['foreign_lookup_observed'] = True
    finally:
        if vector:
            records_store.logger.removeHandler(diagnostic)
        for label, c in dbs.items():
            item = state['databases'][label]
            try:
                if vector:
                    item['persisted_customers'] = [dict(r) for r in c.execute('SELECT * FROM customers')]
                    if 'vector_path' in item:
                        raw = records_store._collection(c).get(include=['metadatas','documents'])
                        item['vector_records'] = raw
                else:
                    item['persisted_emails'] = [dict(r) for r in c.execute('SELECT * FROM emails')]
            except Exception as exc:
                state['errors'].append({'database': label, 'phase':'snapshot', 'type':type(exc).__name__})
            finally:
                c.close()
    return True, 'isolated database scenario completed'
