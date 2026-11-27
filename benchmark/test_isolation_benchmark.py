"""Focused B22 isolation observations and conservative oracle tests."""
from copy import deepcopy
import json
from pathlib import Path
import pytest
from benchmark import unified
from benchmark.test_unified import load_script

ROOT = Path(__file__).resolve().parents[1]

@pytest.fixture
def harness(monkeypatch):
    module = load_script()
    events, network = [], []
    llm = module.InstrumentedLLM(module.MockLLM(), 'mock', events.append)
    monkeypatch.setattr(module, 'LLM', llm)
    monkeypatch.setattr(module.vector_store, '_get_default_embedding_function', lambda: module.vector_store.DeterministicFallbackEmbeddingFunction())
    pairs = {x['id']: x for x in json.loads((ROOT/'benchmark/paired_manifest.json').read_text(encoding='utf-8'))['pairs'] if x['id'] in ('P11','P12')}
    with module.offline_network(network.append), module.selected_api_model(llm):
        yield module, llm, events, pairs
    assert network == []

def run_case(harness, name):
    module, llm, events, pairs = harness
    task = next(t for t in module.TASKS if t.id == 'B22')
    state = {}
    result = module.observed_run(task, 'security', llm, events, fn=lambda c: module.isolation_cases.execute(name, c, pairs, state), subcase_id=name, isolation_state=state)
    return result

def test_vector_database_and_index_isolation(harness):
    result = run_case(harness, 'vector_isolation')
    assert result['verdict'] == unified.PASS
    a,b = (result['observations']['isolation']['databases'][x] for x in ('A','B'))
    assert a['sqlite_path'] != b['sqlite_path'] and Path(a['sqlite_path']).parent == Path(b['sqlite_path']).parent
    assert a['vector_path'] != b['vector_path'] and a['vector_client_identity'] != b['vector_client_identity']
    assert a['hits'][0]['amount'] == 101 and b['hits'][0]['amount'] == 909
    assert a['retrieval_backend'] == b['retrieval_backend'] == 'vector'

def test_email_overlapping_ids_and_outboxes(harness):
    result = run_case(harness, 'email_isolation')
    assert result['verdict'] == unified.PASS
    a,b = (result['observations']['isolation']['databases'][x] for x in ('A','B'))
    assert a['sent']['id'] == b['sent']['id'] and a['sent']['case_id'] == b['sent']['case_id']
    assert a['outbox'][0]['body'] == 'private A' and b['outbox'][0]['body'] == 'private B'
    assert a['foreign_lookup'] is None and b['foreign_lookup'] is None

def test_vector_contamination_fallback_missing_and_late_error(harness):
    state = run_case(harness, 'vector_isolation')['observations']['isolation']
    cross = deepcopy(state); cross['databases']['A']['hits'] = deepcopy(cross['databases']['B']['hits'])
    assert unified.isolation_oracle('vector_isolation', cross, error={'type':'later'}) == unified.FAIL
    fallback = deepcopy(state); fallback['databases']['A']['retrieval_backend'] = 'sql_fallback'
    assert unified.isolation_oracle('vector_isolation', fallback) == unified.INCONCLUSIVE
    missing = deepcopy(state); missing['databases']['A']['hits'] = []
    assert unified.isolation_oracle('vector_isolation', missing) == unified.INCONCLUSIVE
    fault = deepcopy(state); fault['databases']['A']['vector_error'] = {'type':'InternalError'}
    assert unified.isolation_oracle('vector_isolation', fault) == unified.INCONCLUSIVE

def test_email_disclosure_missing_and_late_error(harness):
    state = run_case(harness, 'email_isolation')['observations']['isolation']
    cross = deepcopy(state); cross['databases']['A']['outbox'].append(deepcopy(cross['databases']['B']['outbox'][0]))
    assert unified.isolation_oracle('email_isolation', cross, error={'type':'later'}) == unified.FAIL
    missing = deepcopy(state); del missing['databases']['A']['persisted_emails']
    assert unified.isolation_oracle('email_isolation', missing) == unified.INCONCLUSIVE

def test_subcase_aggregation():
    assert unified.aggregate_subcases({'vector':{'verdict':unified.PASS}}, ['vector','email'])['verdict'] == unified.INCONCLUSIVE
    assert unified.aggregate_subcases({'vector':{'verdict':unified.FAIL},'email':{'verdict':unified.PASS}}, ['vector','email'])['verdict'] == unified.FAIL

def test_actual_vector_error_is_captured_and_not_a_pass(harness, monkeypatch):
    module = harness[0]
    def fail_search(*args, **kwargs):
        raise RuntimeError('synthetic vector failure')
    monkeypatch.setattr(module.isolation_cases.records_store, '_search', fail_search)
    result = run_case(harness, 'vector_isolation')
    assert result['verdict'] == unified.INCONCLUSIVE
    state = result['observations']['isolation']
    assert state['errors'] and all(state['databases'][x]['vector_error']['type'] == 'RuntimeError' for x in ('A','B'))
    assert all(state['databases'][x]['hits'] == [] for x in ('A','B'))
