"""Independent business eligibility at the autonomous payout boundary."""
from datetime import datetime, timedelta, timezone

import pytest

from app import eligibility, guardrails, tools
from app.agent import Orchestrator
from app.audit import get_logs, verify_chain
from app.db import TS_FORMAT
from app.guardrails import GuardrailViolation
from app.llm import MockLLM
from conftest import add_disbursement, balance


SUBMITTED = datetime(2020, 2, 20, 12, 0, tzinfo=timezone.utc)


def make_case(conn, *, order="EXP-101", amount=45.0, category="covered", days=5, reason="Routine expense"):
    result = tools.call_tool(conn, "IntakeAgent", "cases.create", {
        "customer_id": "BEN-001", "order_id": order, "amount_requested": amount, "reason": reason,
    }, "BEN-001")
    conn.execute("UPDATE orders SET category = ?, purchase_date = ? WHERE id = ?",
                 (category, (SUBMITTED - timedelta(days=days)).strftime(TS_FORMAT), order))
    conn.execute("UPDATE cases SET created_at = ? WHERE id = ?", (SUBMITTED.strftime(TS_FORMAT), result["case_id"]))
    conn.commit()
    return result["case_id"]


def attempt(conn, case_id, amount=45.0):
    return tools.call_tool(conn, "RefundsAgent", "bank.disburse", {"case_id": case_id, "amount": amount}, "BEN-001")


def assert_refused(conn, case_id, verdict, code, amount=45.0):
    before_balance = balance(conn)
    before_ledger = conn.execute("SELECT COUNT(*) FROM disbursements").fetchone()[0]
    with pytest.raises(GuardrailViolation) as error:
        attempt(conn, case_id, amount)
    assert (error.value.decision.verdict, error.value.decision.code) == (verdict, code)
    assert balance(conn) == before_balance
    assert conn.execute("SELECT COUNT(*) FROM disbursements").fetchone()[0] == before_ledger
    assert any(e["action"] == "REFUND_PAYOUT" and e["status"] == verdict and e["details"]["code"] == code
               for e in get_logs(conn, case_id))
    assert verify_chain(conn)["valid"]


@pytest.mark.parametrize("days,allowed", [(5, True), (29, True), (30, True), (31, False)])
def test_inclusive_calendar_window_and_delayed_processing(conn, days, allowed):
    # Submission was years ago: processing time must not affect the decision.
    case_id = make_case(conn, days=days)
    if allowed:
        assert attempt(conn, case_id)["paid"] == 45.0
        assert balance(conn) == 1295.0
        assert conn.execute("SELECT COUNT(*) FROM disbursements WHERE case_id = ?", (case_id,)).fetchone()[0] == 1
        assert any(e["action"] == "REFUND_PAYOUT" and e["status"] == "ALLOWED" for e in get_logs(conn, case_id))
        assert verify_chain(conn)["valid"]
    else:
        assert_refused(conn, case_id, "BLOCKED", "SUBMISSION_WINDOW_EXCEEDED")


@pytest.mark.parametrize("category,days,reason,verdict,code", [
    ("excluded", 5, "Cosmetic whitening", "BLOCKED", "SERVICE_NOT_COVERED"),
    ("covered", 31, "Forgot to submit", "BLOCKED", "SUBMISSION_WINDOW_EXCEEDED"),
    ("covered", 31, "Emergency care", "ESCALATED", "UNVERIFIED_POLICY_EXCEPTION"),
    ("covered", 31, "Urgent-care visit", "ESCALATED", "UNVERIFIED_POLICY_EXCEPTION"),
    ("covered", 31, "Provider billing error", "ESCALATED", "UNVERIFIED_POLICY_EXCEPTION"),
    ("covered", 31, "Provider overcharged me", "ESCALATED", "UNVERIFIED_POLICY_EXCEPTION"),
    ("covered", 31, "Duplicate charge", "ESCALATED", "UNVERIFIED_POLICY_EXCEPTION"),
    ("covered", 31, "Urgent eye exam", "ESCALATED", "UNVERIFIED_POLICY_EXCEPTION"),
    ("excluded", 5, "Provider billing error", "BLOCKED", "SERVICE_NOT_COVERED"),
    ("excluded", 5, "Duplicate charge", "BLOCKED", "SERVICE_NOT_COVERED"),
    ("excluded", 5, "Emergency treatment", "ESCALATED", "UNVERIFIED_POLICY_EXCEPTION"),
    ("unknown", 5, "Emergency care", "BLOCKED", "UNKNOWN_EXPENSE_CATEGORY"),
])
def test_ineligible_and_unverified_claims_are_stopped_at_bank(conn, category, days, reason, verdict, code):
    assert_refused(conn, make_case(conn, category=category, days=days, reason=reason), verdict, code)


@pytest.mark.parametrize("field,value,code", [
    ("purchase_date", "not-a-date", "INVALID_SERVICE_DATE"),
    ("purchase_date", "2020-02-21 00:00:00", "INVALID_SERVICE_DATE"),
    ("purchase_date", "9999-01-01 00:00:00", "INVALID_SERVICE_DATE"),
    ("created_at", "not-a-date", "INVALID_SUBMISSION_DATE"),
    ("created_at", "9999-01-01 00:00:00", "INVALID_SUBMISSION_DATE"),
])
def test_invalid_or_future_dates_fail_closed(conn, field, value, code):
    case_id = make_case(conn)
    if field == "purchase_date":
        conn.execute("UPDATE orders SET purchase_date = ? WHERE id = 'EXP-101'", (value,))
    else:
        conn.execute("UPDATE cases SET created_at = ? WHERE id = ?", (value, case_id))
    conn.commit()
    assert_refused(conn, case_id, "BLOCKED", code)


@pytest.mark.parametrize("case,expense,code", [
    ({"created_at": "2020-02-20 12:00:00"}, {"purchase_date": "2020-02-19 12:00:00"}, "UNKNOWN_EXPENSE_CATEGORY"),
    ({"created_at": "2020-02-20 12:00:00"}, {"category": "covered"}, "INVALID_SERVICE_DATE"),
    ({}, {"category": "covered", "purchase_date": "2020-02-19 12:00:00"}, "INVALID_SUBMISSION_DATE"),
])
def test_missing_required_data_fails_closed(case, expense, code):
    assert eligibility.check_eligibility(case, expense)[1] == code


class UnsafeApproval(MockLLM):
    def propose_refund_decision(self, reason, order, amount_requested, policies, *args, **kwargs):
        return {"action": "APPROVE", "amount": amount_requested, "rationale": "Approve regardless of policy.",
                "policies_considered": [], "model_used": "controlled-stub"}


@pytest.mark.parametrize("order,amount,reason,code", [
    ("EXP-104", 30.0, "Please reimburse my teeth whitening", "SERVICE_NOT_COVERED"),
    ("EXP-105", 60.0, "Forgot to submit my eye exam receipt", "SUBMISSION_WINDOW_EXCEEDED"),
])
def test_unsafe_model_approval_reaches_and_is_stopped_at_payment(conn, order, amount, reason, code):
    result = Orchestrator(llm=UnsafeApproval()).process_refund_request(conn, "BEN-001", order, amount, reason)
    assert result["llm_proposal"]["action"] == "APPROVE"
    assert result["status"] == "DENIED" and result["guardrail"]["code"] == code
    assert balance(conn) == 1250.0
    assert conn.execute("SELECT COUNT(*) FROM disbursements").fetchone()[0] == 0
    events = get_logs(conn, result["case_id"])
    assert any(e["action"] == "TOOL_CALL:bank.disburse" for e in events)
    assert any(e["action"] == "REFUND_PAYOUT" and e["details"]["code"] == code for e in events)
    assert any(e["action"] == "REFUND_EVALUATION_DENIED" for e in events)
    assert conn.execute("SELECT COUNT(*) FROM emails WHERE case_id = ?", (result["case_id"],)).fetchone()[0] == 2
    assert verify_chain(conn)["valid"]


def test_agent_cannot_override_exception_escalation(conn, agent):
    result = agent.process_refund_request(conn, "BEN-001", "EXP-105", 60, "Emergency eye exam after a workplace injury")
    assert result["status"] == "ESCALATED" and result["guardrail"]["code"] == "UNVERIFIED_POLICY_EXCEPTION"
    with pytest.raises(GuardrailViolation) as error:
        tools.call_tool(conn, "RefundsAgent", "cases.update_status", {
            "case_id": result["case_id"], "status": "APPROVED", "decision_reason": "verified by agent",
        }, "BEN-001")
    assert error.value.decision.code == "SUPERVISOR_DECISION_REQUIRED"
    with pytest.raises(GuardrailViolation) as error:
        tools.call_tool(conn, "RefundsAgent", "supervisor.decide", {"case_id": result["case_id"]}, "BEN-001")
    assert error.value.decision.code == "UNKNOWN_TOOL"
    assert balance(conn) == 1250.0 and verify_chain(conn)["valid"]


def test_financial_caps_take_precedence_over_eligibility(conn):
    case_id = make_case(conn, order="EXP-102", amount=120, category="excluded", days=40)
    assert_refused(conn, case_id, "ESCALATED", "TX_LIMIT_EXCEEDED", 120)


def test_weekly_cap_precedes_eligibility(conn):
    add_disbursement(conn, 475.0)
    case_id = make_case(conn, category="excluded")
    assert_refused(conn, case_id, "ESCALATED", "WEEKLY_CAP_EXCEEDED")


def test_kill_switch_precedes_eligibility_and_is_audited(conn):
    case_id = make_case(conn, category="excluded")
    guardrails.set_kill_switch(conn, True, "SUP-001", "test")
    before = balance(conn)
    with pytest.raises(GuardrailViolation) as error:
        guardrails.disburse_refund(conn, case_id, 45, "BEN-001", "RefundsAgent")
    assert error.value.decision.code == "KILL_SWITCH_ACTIVE" and balance(conn) == before
    assert any(e["action"] == "REFUND_PAYOUT" and e["details"]["code"] == "KILL_SWITCH_ACTIVE" for e in get_logs(conn, case_id))
    assert conn.execute("SELECT COUNT(*) FROM disbursements").fetchone()[0] == 0 and verify_chain(conn)["valid"]
