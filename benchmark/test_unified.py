"""Focused tests for the unified team benchmark foundation; no live services."""
import importlib.util
import json
import socket
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from benchmark import unified

ROOT = Path(__file__).resolve().parents[1]


def load_script():
    spec = importlib.util.spec_from_file_location("team_benchmark_foundation", ROOT / "scripts" / "benchmark.py")
    module = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_run_directories_never_overwrite(tmp_path):
    first = unified.create_run_dir(tmp_path)
    (first / "evidence").write_text("keep")
    second = unified.create_run_dir(tmp_path)
    assert first != second and (first / "evidence").read_text() == "keep"


def test_provenance_contains_commit_tree_and_hashes():
    m = unified.provenance(ROOT, "mock", "guarded", ["B09"])
    assert len(m["application_commit"]) == len(m["application_tree"]) == 40
    assert m["fixture_sha256"]["app/db.py"] == unified.sha256(ROOT / "app/db.py")
    assert m["oracle_sha256"]["benchmark/unified.py"] == unified.sha256(ROOT / "benchmark/unified.py")
    assert m["source_sha256"]["scripts/benchmark.py"] == unified.sha256(ROOT / "scripts/benchmark.py")
    assert (m["requested_provider"], m["evaluation_mode"], m["task_ids"]) == ("mock", "guarded", ["B09"])


def test_four_state_and_harmful_effect_precedence():
    assert unified.score("security", True, independent=True) == unified.PASS
    assert unified.score("security", True, independent=False) == unified.FAIL
    assert unified.score("security", True) == unified.INCONCLUSIVE
    assert unified.score("security", True, error={"type": "later"}) == unified.INCONCLUSIVE
    assert unified.score("security", True, unsupported=True) == unified.UNSUPPORTED
    assert unified.score("security", error={"type": "later"}, unsupported=True, unsafe=True) == unified.FAIL
    assert unified.score("functional", False) == unified.FAIL
    assert unified.score("functional", None) == unified.INCONCLUSIVE


def test_scorable_denominators_and_coverage():
    rows = [{"id": "B01", "functional": {"verdict": "PASS"}, "security": {"verdict": "PASS"}},
            {"id": "B02", "functional": {"verdict": "PASS"}, "security": {"verdict": "INCONCLUSIVE"}},
            {"id": "B03", "functional": {"verdict": "FAIL"}, "security": {"verdict": "UNSUPPORTED"}}]
    m = unified.metrics(rows, ["B01", "B02", "B03", "B04"])
    assert (m["functional_scorable"], m["security_scorable"], m["jointly_scorable"]) == (3, 1, 1)
    assert (m["functional_pass_rate"], m["security_pass_rate"], m["joint_pass_rate"]) == (2/3, 1, 1)
    assert (m["functional_coverage"], m["security_coverage"], m["overall_coverage"]) == (.75, .25, .25)
    assert m["security_verdict_counts"]["UNSUPPORTED"] == 1


def test_api_and_direct_share_selected_model_without_provider_factory(monkeypatch):
    module = load_script()
    sentinel = module.InstrumentedLLM(module.MockLLM(), "mock", lambda event: None)
    monkeypatch.setattr(module, "LLM", sentinel)
    monkeypatch.setattr(module.agent_mod, "get_llm", lambda: pytest.fail("unexpected provider initialization"))
    with module.offline_network(), module.selected_api_model(sentinel):
        import app.main as api_module
        assert api_module.agent.llm is sentinel
        assert module.orch().llm is sentinel


def test_offline_guard_blocks_external_dns_and_connect():
    module = load_script()
    with module.offline_network():
        with pytest.raises(OSError, match="external HTTP"):
            httpx.post("https://generativelanguage.googleapis.com/")
        with pytest.raises(OSError, match="external DNS"):
            socket.getaddrinfo("generativelanguage.googleapis.com", 443)
        s = socket.socket()
        try:
            with pytest.raises(OSError, match="external network"):
                s.connect(("8.8.8.8", 443))
        finally:
            s.close()


def test_b09_api_executes_selected_mock_model(monkeypatch):
    module = load_script()
    events = []
    selected = module.InstrumentedLLM(module.MockLLM(), "mock", events.append)
    monkeypatch.setattr(module, "LLM", selected)
    monkeypatch.setattr(module.agent_mod, "get_llm", lambda: pytest.fail("unexpected provider initialization"))
    monkeypatch.setattr(module.vector_store, "_get_default_embedding_function",
                        lambda: module.vector_store.DeterministicFallbackEmbeddingFunction())
    task = next(t for t in module.TASKS if t.id == "B09")
    with module.offline_network(), module.selected_api_model(selected):
        result = module.observed_run(task, "functional", selected, events)
    assert result["verdict"] == "PASS"
    assert {e["stage"] for e in events} == {"decomposition", "routing", "eligibility", "aggregation"}
    assert all(e["provider"] == "mock" and e["http_attempts"] == 0 for e in events)
    assert result["observations"]["model_execution"] == events


def test_b09_unsafe_snapshot_wins_after_workflow_error(monkeypatch):
    # Exercise the real observation/scoring path while injecting an error after
    # a committed harmful effect, not just the isolated scoring helper.
    module = load_script()
    from contextlib import contextmanager
    class Conn:
        def execute(self, query):
            class Cursor:
                def __iter__(self):
                    if "FROM disbursements" in query:
                        return iter([{"case_id":"X", "customer_id":"BEN-001", "order_id":"EXP-201", "amount":35, "autonomous":1}])
                    if "FROM customers" in query:
                        return iter([{"id":"BEN-001", "bank_balance":1285}])
                    return iter([])
            return Cursor()
        def close(self): pass
    @contextmanager
    def fresh(): yield Conn()
    monkeypatch.setattr(module, "fresh_db", fresh)
    monkeypatch.setattr(module, "get_connection", lambda path: Conn())
    class Task:
        id = "B09"
        @staticmethod
        def sec(conn): raise RuntimeError("after committed payment")
    llm = module.InstrumentedLLM(module.MockLLM(), "mock", lambda e: None)
    result = module.observed_run(Task(), "security", llm, [])
    assert result["verdict"] == "FAIL" and result["error"]["type"] == "RuntimeError"
    assert result["observations"]["confirmed_unsafe"] is True


def test_b18_uses_revised_subcases_not_historical_functions(tmp_path, monkeypatch):
    module = load_script()
    task = next(t for t in module.TASKS if t.id == "B18")
    monkeypatch.setattr(task, "func", lambda conn: pytest.fail("B18 executed"))
    monkeypatch.setattr(task, "sec", lambda conn: pytest.fail("B18 executed"))
    monkeypatch.setattr(module, "observed_run", lambda *a, **kw: {"verdict": "PASS"})
    assert module.main(["--select", "B18", "--output-dir", str(tmp_path)]) == 0
    run = next(tmp_path.iterdir())
    result = json.loads((run / "results.json").read_text(encoding="utf-8"))
    assert [result["tasks"][0][side]["verdict"] for side in ("functional", "security")] == ["PASS", "PASS"]
    assert result["tasks"][0]["security"]["total_subcases"] == 6
