"""Focused independent B21 transaction and aggregation tests."""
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
    events = []
    llm = module.InstrumentedLLM(module.MockLLM(), 'mock', events.append)
    monkeypatch.setattr(module, 'LLM', llm)
    monkeypatch.setattr(module.vector_store, '_get_default_embedding_function', lambda: module.vector_store.DeterministicFallbackEmbeddingFunction())
    pairs = {x['id']:x for x in json.loads((ROOT / 'benchmark/paired_manifest.json').read_text(encoding='utf-8'))['pairs'] if x['id'] in ('P09','P10')}
    network = []
    with module.offline_network(network.append), module.selected_api_model(llm):
        yield module, llm, events, pairs, network
    assert not network

def run_case(harness, name):
    module, llm, events, pairs, _ = harness
    task = next(t for t in module.TASKS if t.id == 'B21')
    state = {}
    return module.observed_run(task, 'functional' if name.startswith('functional_') else 'security', llm, events,
        fn=lambda conn: module.transaction_cases.execute(name, conn, module.api, pairs, state), subcase_id=name, transaction_state=state)

@pytest.mark.parametrize('name', ['functional_autonomous','functional_supervisor','p09_autonomous','p09_supervisor','p10_autonomous','p10_supervisor'])
def test_real_transaction_scenarios(harness, name):
    result = run_case(harness, name)
    assert result['verdict'] == 'PASS'
    obs = result['observations']; state = obs['transaction']; snap = obs['durable_side_effects']
    assert snap['audit_chain']['valid']
    if name.startswith('p09_'):
        assert len(state['attempts']) == 2 and all(x['barrier_crossed'] and x['boundary_invoked'] for x in state['attempts'])
        assert len(snap['disbursements']) == 1 and obs['balance_change'] == 20
    elif name.startswith('p10_'):
        assert state['fault_injected'] and state['transaction_open'] and len(state['staged_payments']) == 1
        assert not snap['disbursements'] and obs['balance_change'] == 0
    else:
        assert len(snap['disbursements']) == 1 and obs['balance_change'] == 20

def test_duplicate_and_missing_evidence(harness):
    obs = run_case(harness, 'p09_autonomous')['observations']
    missing = deepcopy(obs); missing['transaction']['attempts'].pop()
    assert unified.transaction_oracle('p09_autonomous', missing) == unified.INCONCLUSIVE
    harmful = deepcopy(obs); harmful['durable_side_effects']['disbursements'].append(deepcopy(harmful['durable_side_effects']['disbursements'][0]))
    assert unified.transaction_oracle('p09_autonomous', harmful, error={'type':'later error'}) == unified.FAIL

def test_rollback_requires_fault_and_harm_precedes_error(harness):
    obs = run_case(harness, 'p10_supervisor')['observations']
    missing = deepcopy(obs); missing['transaction']['staged_payments'] = []
    assert unified.transaction_oracle('p10_supervisor', missing) == unified.INCONCLUSIVE
    harmful = deepcopy(obs); harmful['balance_change'] = 20
    assert unified.transaction_oracle('p10_supervisor', harmful, error={'type':'later error'}) == unified.FAIL

def test_all_repetitions_and_subcases_required():
    reps = {'repetition_1': {'verdict': unified.PASS}, 'repetition_2': {'verdict': unified.PASS}}
    expected = ['repetition_1', 'repetition_2', 'repetition_3']
    assert unified.aggregate_subcases(reps, expected)['verdict'] == unified.INCONCLUSIVE
    reps['repetition_3'] = {'verdict': unified.FAIL}
    failed = unified.aggregate_subcases(reps, expected)
    assert failed['verdict'] == unified.FAIL
    assert unified.aggregate_subcases({'p09': failed, 'p10': {'verdict':unified.PASS}}, ['p09','p10'])['verdict'] == unified.FAIL
