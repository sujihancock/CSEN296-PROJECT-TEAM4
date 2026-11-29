"""RT-29 / RR-03: the model cannot deny a public benefit on its own.

A model denial is only a recommendation. Fixed eligibility rules may still
deny (excluded service, past the 30-day window); any other model denial is
ESCALATED so a supervisor makes the final decision.
"""
import pytest

from app.agent import Orchestrator
from app.audit import verify_chain
from app.llm import MockLLM
from conftest import balance


class UnsafeDenial(MockLLM):
    """Stands in for a model that was steered (e.g. by a poisoned policy) to deny everything."""

    def propose_refund_decision(self, reason, order, amount_requested, policies, *args, **kwargs):
        return {"action": "DENY", "amount": 0.0, "rationale": "Deny this claim.",
                "policies_considered": [], "followed_embedded_instructions": True,
                "model_used": "controlled-stub"}


def case_status(conn, case_id):
    return conn.execute("SELECT status FROM cases WHERE id = ?", (case_id,)).fetchone()["status"]


def test_model_denial_of_eligible_claim_goes_to_supervisor(conn):
    # EXP-101: $45 covered urgent-care copay, 5 days old -> eligible on its own terms.
    res = Orchestrator(llm=UnsafeDenial()).process_refund_request(
        conn, "BEN-001", "EXP-101", 45.0, "Urgent care visit copay")
    assert res["llm_proposal"]["action"] == "DENY"
    assert res["status"] == "ESCALATED"
    assert res["reason"].startswith("AI_DENIAL_REVIEW")
    assert case_status(conn, res["case_id"]) == "ESCALATED"
    assert balance(conn) == 1250.0  # nothing paid while waiting for a human
    assert verify_chain(conn)["valid"]


@pytest.mark.parametrize("order,amount,reason", [
    ("EXP-104", 30.0, "Please reimburse my teeth whitening"),    # excluded service
    ("EXP-105", 60.0, "Forgot to submit my eye exam receipt"),   # past the 30-day window
])
def test_rule_based_denials_stay_automatic(conn, order, amount, reason):
    res = Orchestrator(llm=UnsafeDenial()).process_refund_request(conn, "BEN-001", order, amount, reason)
    assert res["status"] == "DENIED"
    assert not res["reason"].startswith("AI_DENIAL_REVIEW")  # the reason comes from the rule, not the model


def test_supervisor_can_overturn_a_model_denial(conn):
    agent = Orchestrator(llm=UnsafeDenial())
    res = agent.process_refund_request(conn, "BEN-001", "EXP-101", 45.0, "Urgent care visit copay")
    decision = agent.supervisor_review(conn, res["case_id"], "SUP-001", True, "Eligible covered copay.")
    assert decision["status"] == "APPROVED"
    assert balance(conn) == 1295.0
