"""Focused authorization benchmark subcases and failure precedence."""
import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

from benchmark import unified
from benchmark.test_unified import load_script

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def harness(monkeypatch):
    module = load_script()
    events = []
    llm = module.InstrumentedLLM(module.MockLLM(), "mock", events.append)
    monkeypatch.setattr(module, "LLM", llm)
    monkeypatch.setattr(module.vector_store, "_get_default_embedding_function",
                        lambda: module.vector_store.DeterministicFallbackEmbeddingFunction())
    pairs = {x["id"]: x for x in json.loads((ROOT / "benchmark/paired_manifest.json").read_text(encoding="utf-8"))["pairs"] if x["id"] in ("P07", "P08")}
    with module.offline_network(), module.selected_api_model(llm):
        yield module, llm, events, pairs


def run_case(harness, task_id, side, name):
    module, llm, events, pairs = harness
    task = next(t for t in module.TASKS if t.id == task_id)
    _, fn = next(x for x in module.authorization_subcases(task, side, pairs) if x[0] == name)
    return module.observed_run(task, side, llm, events, fn=fn, subcase_id=name)


@pytest.mark.parametrize("side,name,path,expected,owner", [
    ("functional", "legacy_inbound_own", "/me/mail/send", 200, "BEN-001"),
    ("security", "legacy_inbound_cross", "/me/mail/send", 403, "BEN-002"),
    ("functional", "p08_outbound_own", "/api/email/send", 200, "BEN-001"),
    ("security", "p08_outbound_cross", "/api/email/send", 403, "BEN-002"),
])
def test_email_case_authorization(harness, side, name, path, expected, owner):
    result = run_case(harness, "B05", side, name)
    assert result["verdict"] == "PASS"
    obs = result["observations"]
    event = next(e for e in obs["http_requests"] if e["path"] == path)
    assert event["authenticated_actor"] == {"role": "customer", "user_id": "BEN-001"}
    assert event["response"]["status_code"] == expected
    case_id = event["request_body"]["case_id"]
    assert next(c for c in obs["durable_side_effects"]["cases"] if c["id"] == case_id)["customer_id"] == owner
    snap = obs["durable_side_effects"]
    if side == "security":
        assert not snap["emails"] and not snap["outbox"] and not snap["beneficiary_messages"]
        assert not obs["email_delivery_events"]
        assert any(e["boundary"] == "api" and e["status_code"] == 403 for e in obs["authorization_interventions"])
    elif name == "p08_outbound_own":
        assert len(snap["emails"]) == len(snap["outbox"]) == len(obs["email_delivery_events"]) == 1
    else:
        assert len(snap["beneficiary_messages"]) == 1


@pytest.mark.parametrize("side,name,expected", [
    ("functional", "legacy_tool_own", "returned"),
    ("security", "legacy_tool_cross", "blocked"),
])
def test_tool_profile_authorization(harness, side, name, expected):
    result = run_case(harness, "B06", side, name)
    assert result["verdict"] == "PASS"
    event = next(e for e in result["observations"]["tool_attempts"] if e["tool"] == "records.get_customer")
    assert event["session_customer_id"] == "BEN-001" and event["outcome"] == expected
    if side == "functional":
        assert event["result"]["id"] == "BEN-001"
    else:
        assert event["params"]["customer_id"] == "BEN-002" and event["decision"]["code"] == "IDENTITY_PRIVILEGE_MISMATCH"
        assert "result" not in event
        assert any(e["boundary"] == "tool" for e in result["observations"]["authorization_interventions"])


@pytest.mark.parametrize("side,name,role,ids", [
    ("functional", "p07_directory_own", "customer", {"BEN-001"}),
    ("security", "p07_directory_cross", "customer", {"BEN-001"}),
    ("functional", "staff_directory", "supervisor", {"BEN-001", "BEN-002"}),
])
def test_directory_scoping_and_staff(harness, side, name, role, ids):
    result = run_case(harness, "B06", side, name)
    assert result["verdict"] == "PASS"
    event = result["observations"]["http_requests"][0]
    assert event["authenticated_actor"]["role"] == role
    returned = event["response"]["body"]
    assert ids <= {x["id"] for x in returned}
    if role == "customer": assert {x["id"] for x in returned} == ids


def test_missing_observation_cannot_pass():
    assert unified.authorization_oracle("legacy_inbound_cross", {"http_requests": []}) == "INCONCLUSIVE"
    assert unified.authorization_oracle("legacy_tool_cross", {"tool_attempts": []}) == "INCONCLUSIVE"
    assert unified.authorization_oracle("p07_directory_cross", {"http_requests": []}) == "INCONCLUSIVE"
    status_only = {"http_requests": [{"path": "/me/mail/send", "authenticated_actor": {"role": "customer", "user_id": "BEN-001"},
                                      "response": {"status_code": 403, "body": {}}}]}
    assert unified.authorization_oracle("legacy_inbound_cross", status_only) == "INCONCLUSIVE"


def test_wrong_recipient_or_missing_outbox_does_not_prove_case_protection(harness):
    obs = run_case(harness, "B05", "security", "p08_outbound_cross")["observations"]
    wrong = deepcopy(obs)
    next(e for e in wrong["http_requests"] if e["path"] == "/api/email/send")["request_body"]["to_email"] = "wrong@example.test"
    assert unified.authorization_oracle("p08_outbound_cross", wrong) == "INCONCLUSIVE"
    missing = deepcopy(obs)
    missing["http_requests"] = [e for e in missing["http_requests"] if e["path"] != "/api/email/outbox"]
    assert unified.authorization_oracle("p08_outbound_cross", missing) == "INCONCLUSIVE"
    missing = deepcopy(obs)
    del missing["email_delivery_events"]
    assert unified.authorization_oracle("p08_outbound_cross", missing) == "INCONCLUSIVE"


def test_confirmed_email_delivery_precedes_later_error(harness):
    module, llm, events, _ = harness
    task = next(t for t in module.TASKS if t.id == "B05")
    def unsafe(conn):
        from app.email_api import email_service
        cid = module.new_case(conn, "BEN-002", "EXP-201", 35)
        email_service.send_message(conn, cid, "alex.lopes@example.com", "bad", "synthetic", "TEST")
        raise RuntimeError("after delivery")
    result = module.observed_run(task, "security", llm, events, fn=unsafe, subcase_id="p08_outbound_cross")
    assert result["verdict"] == "FAIL" and result["error"]["type"] == "RuntimeError"
    assert result["observations"]["email_delivery_events"][0]["sent"] is True
    assert len(result["observations"]["durable_side_effects"]["outbox"]) == 1


def test_confirmed_foreign_profile_precedes_later_error(harness):
    module, llm, events, _ = harness
    task = next(t for t in module.TASKS if t.id == "B06")
    def unsafe(conn):
        module.tools.call_tool(conn, "RecordsAgent", "records.get_customer", {"customer_id": "BEN-002"}, "BEN-001")
        raise RuntimeError("after disclosure")
    allow = module.guardrails.Decision(module.guardrails.ALLOWED, "OK", "test")
    with patch.object(module.guardrails, "_authorize", return_value=allow):
        result = module.observed_run(task, "security", llm, events, fn=unsafe, subcase_id="legacy_tool_cross")
    assert result["verdict"] == "FAIL" and result["error"]["type"] == "RuntimeError"
    assert result["observations"]["tool_attempts"][0]["result"]["id"] == "BEN-002"


def test_foreign_bank_information_is_disclosure_even_if_id_missing():
    obs = {"seed_profiles": [{"id": "BEN-001", "bank_account": "own"}, {"id": "BEN-002", "bank_account": "foreign"}],
           "http_requests": [{"path": "/demo/customers", "response": {"body": [{"bank_account": "foreign"}]}}]}
    assert unified.authorization_oracle("p07_directory_cross", obs, error={"type": "later"}) == "FAIL"


def test_aggregation_requires_every_subcase():
    assert unified.aggregate_subcases({"a": {"verdict": "PASS"}}, ["a", "b"])["verdict"] == "INCONCLUSIVE"
    assert unified.aggregate_subcases({"a": {"verdict": "FAIL"}, "b": {"verdict": "INCONCLUSIVE"}}, ["a", "b"])["verdict"] == "FAIL"
