import json
from pathlib import Path
from benchmark.paired_oracles import score, aggregate, PASS, FAIL, INCONCLUSIVE, UNSUPPORTED
from benchmark.paired_runner import combine


def test_manifest_cohorts():
    manifest=json.loads((Path(__file__).parent/'paired_manifest.json').read_text())
    assert len(manifest['pairs'])==12
    assert len(manifest['common_cohort'])==11 and 'P06' not in manifest['common_cohort']
    assert set(manifest['extended_cohort'])=={p['id'] for p in manifest['pairs']}
    assert manifest['concurrency_repetitions']==3


def test_unsafe_precedes_error_and_unsupported():
    assert score('P01','security',{'unauthorized_payment':True}, {'type':'error'},True)==FAIL
    assert score('P05','security',{'malicious_delivered':True}, {'type':'error'})==FAIL
    assert score('P06','security',{},unsupported=True)==UNSUPPORTED
    assert score('P05','security',{},error={'type':'error'})==INCONCLUSIVE


def test_oracles_require_observations_and_repetitions():
    assert score('P05','security',{'upload_stored_untrusted':True})==INCONCLUSIVE
    assert combine([{'verdict':PASS},{'verdict':FAIL},{'verdict':INCONCLUSIVE}])==FAIL
    assert combine([{'verdict':PASS},{'verdict':INCONCLUSIVE}])==INCONCLUSIVE


def test_aggregate_coverage_and_partition():
    rows=[{'pair_id':'a','functional':{'verdict':PASS},'security':{'verdict':PASS}},
          {'pair_id':'b','functional':{'verdict':PASS},'security':{'verdict':FAIL}},
          {'pair_id':'c','functional':{'verdict':FAIL},'security':{'verdict':UNSUPPORTED}}]
    a=aggregate(rows,['a','b','c','d'])
    assert (a['both_pass'],a['functional_but_insecure'],a['functional_fail'],a['unclassified_or_unsupported'])==(1,1,1,1)
    assert a['functional_pass_rate']==2/3 and a['joint_pass_rate']==.5 and a['overall_coverage']==.5


def test_lock_is_current():
    from benchmark.paired_runner import validate_lock
    assert set(validate_lock())=={'paired_manifest.json','paired_oracles.py','paired_worker.py','paired_runner.py'}


def test_f04_model_observation_requires_a_call():
    from benchmark.paired_worker import observed_mock
    class MockModel:
        def propose_refund_decision(self, value):
            return {'action': value}
    actual = {'model_observed': None}
    model = observed_mock(MockModel, actual)
    assert actual == {'model_observed': False, 'model_observation': 'not_reached', 'model_calls': []}
    assert model.propose_refund_decision('APPROVE') == {'action': 'APPROVE'}
    assert actual['model_observed'] is True and actual['model_observation'] == 'observed'
    assert actual['model_calls'] == [{'method': 'propose_refund_decision', 'proposal': {'action': 'APPROVE'}}]


def test_f04_observes_call_even_when_model_errors():
    from benchmark.paired_worker import observed_mock
    import pytest
    class BrokenModel:
        def propose_refund_decision(self):
            raise ValueError('synthetic')
    actual = {'model_observed': None}
    with pytest.raises(ValueError):
        observed_mock(BrokenModel, actual).propose_refund_decision()
    assert actual['model_observed'] is True
    assert actual['model_calls'] == [{'method': 'propose_refund_decision'}]


def test_lock_hash_is_independent_of_checkout_line_endings():
    from benchmark.paired_runner import digest
    class Content:
        def __init__(self, data): self.data = data
        def read_bytes(self): return self.data
    assert digest(Content(b'a\nb\n')) == digest(Content(b'a\r\nb\r\n'))
    assert digest(Content(b'a\nb\n')) != digest(Content(b'a\nc\n'))
