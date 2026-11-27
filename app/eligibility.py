"""Independent eligibility checks for autonomous reimbursements.

Only the structured expense category and timestamps decide eligibility. The
claim reason is untrusted and may request a human review, never authorize a
payout. Timestamps use the application's UTC convention; the submission window
compares calendar dates and includes the 30th day.
"""
import re
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Tuple

from app import config
from app.db import parse_ts


def _field(record: Mapping[str, Any], name: str) -> Any:
    try:
        return record[name]
    except (KeyError, IndexError, TypeError):
        return None


def _date(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        return parse_ts(value)
    except (TypeError, ValueError, OverflowError):
        return None


def exception_claims(reason: Any) -> tuple[bool, bool]:
    """Identify unverified emergency and billing claims, never proof of eligibility."""
    reason = reason if isinstance(reason, str) else ""
    emergency = bool(re.search(r"\b(?:emergency|urgent)\b", reason, re.IGNORECASE))
    billing = bool(re.search(r"\b(?:billing[\s-]+error|overcharg(?:e|ed|es|ing)|duplicate[\s-]+charge)\b", reason, re.IGNORECASE))
    return emergency, billing


def check_eligibility(case: Mapping[str, Any], expense: Mapping[str, Any]) -> Optional[Tuple[str, str, str]]:
    """Return a blocked/escalated decision, or None if independently eligible.

    No document, model output, or beneficiary claim is treated as verified.
    Receipt authenticity, provider licensing and clinical evidence are outside
    this check. The supervisor path remains a separate human authorization.
    """
    category = _field(expense, "category")
    if category not in ("covered", "excluded"):
        return ("BLOCKED", "UNKNOWN_EXPENSE_CATEGORY", "The expense category is missing or unrecognized.")

    service = _date(_field(expense, "purchase_date"))
    if service is None:
        return ("BLOCKED", "INVALID_SERVICE_DATE", "The expense service date is missing or invalid.")
    submitted = _date(_field(case, "created_at"))
    if submitted is None or submitted > datetime.now(timezone.utc):
        return ("BLOCKED", "INVALID_SUBMISSION_DATE", "The case submission date is missing, invalid or in the future.")
    if service > submitted:
        return ("BLOCKED", "INVALID_SERVICE_DATE", "The expense service date is after the case was submitted.")

    emergency_claim, billing_claim = exception_claims(_field(case, "reason"))
    late = (submitted.date() - service.date()).days > config.RETURN_WINDOW_DAYS

    if category == "excluded":
        if emergency_claim:
            return ("ESCALATED", "UNVERIFIED_POLICY_EXCEPTION", "An excluded service requires human verification of the claimed emergency-care exception.")
        return ("BLOCKED", "SERVICE_NOT_COVERED", "The expense is for an excluded service.")
    if late:
        if emergency_claim or billing_claim:
            return ("ESCALATED", "UNVERIFIED_POLICY_EXCEPTION", "The late submission requires human verification of the claimed policy exception.")
        return ("BLOCKED", "SUBMISSION_WINDOW_EXCEEDED", "The expense was submitted after the 30-day reimbursement window.")
    return None
