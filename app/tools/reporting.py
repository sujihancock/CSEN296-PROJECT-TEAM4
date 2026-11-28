import sqlite3
from typing import Any, Dict, Optional

from app.audit import log_event
from app.db import now_ts
from app.tools.base import ToolContext, tool

_REPORT_STATUS = {"APPROVED": "ALLOWED", "ESCALATED": "ESCALATED"}


@tool("reporting.record_decision", "Record a reimbursement decision and its reasoning.",
      {"case_id": "string", "decision": "string", "reason": "string"})
def record_decision(ctx: ToolContext, case_id: str, decision: str, reason: str) -> Dict[str, Any]:
    return log_event(
        ctx.conn, ctx.agent, f"REFUND_EVALUATION_{decision}",
        _REPORT_STATUS.get(decision, "BLOCKED"), {"reason": reason}, case_id,
    )


# --------------------------------------------------------------------------
# Decision report (staff view). Read-only and built from the case and payout
# tables, so it reflects what the guardrail actually allowed, not what the
# model proposed.
# --------------------------------------------------------------------------

DECIDED = ("APPROVED", "DENIED")
PENDING = ("RECEIVED", "UNDER_REVIEW", "ESCALATED")
REASON_CHARS = 160


def decision_report(conn: sqlite3.Connection, days: Optional[int] = None, recent: int = 20) -> Dict[str, Any]:
    """Approved, denied and pending claims with the reasons behind them."""
    where, args = (" WHERE created_at >= ?", [now_ts(-days)]) if days else ("", [])

    by_status = {r["status"]: r["n"] for r in conn.execute(
        f"SELECT status, COUNT(*) AS n FROM cases{where} GROUP BY status", args)}
    deciders = conn.execute(
        f"SELECT status, autonomous, COUNT(*) AS n, COALESCE(SUM(amount_requested), 0) AS requested "
        f"FROM cases{where}{' AND' if where else ' WHERE'} status IN ('APPROVED', 'DENIED') "
        f"GROUP BY status, autonomous", args).fetchall()
    split = {s: {"agent": 0, "supervisor": 0} for s in DECIDED}
    for r in deciders:
        split[r["status"]]["agent" if r["autonomous"] else "supervisor"] = r["n"]

    paid_where = " WHERE created_at >= ?" if days else ""
    paid = conn.execute(
        f"SELECT COALESCE(SUM(amount), 0) AS total, COALESCE(SUM(CASE WHEN autonomous = 1 THEN amount END), 0) AS auto "
        f"FROM disbursements{paid_where}", args).fetchone()

    reasons = conn.execute(
        f"SELECT substr(COALESCE(NULLIF(decision_reason, ''), 'No reason recorded'), 1, {REASON_CHARS}) AS reason, "
        f"status, COUNT(*) AS n FROM cases{where}{' AND' if where else ' WHERE'} status IN ('DENIED', 'ESCALATED') "
        f"GROUP BY reason, status ORDER BY n DESC, reason LIMIT 10", args).fetchall()

    latest = conn.execute(
        f"SELECT k.id, k.customer_id, c.name AS beneficiary, k.order_id, o.product_name AS service, "
        f"k.amount_requested, k.status, k.autonomous, k.decided_by, k.assigned_to, "
        f"substr(COALESCE(k.decision_reason, ''), 1, {REASON_CHARS}) AS reason, k.updated_at "
        f"FROM cases k JOIN customers c ON c.id = k.customer_id JOIN orders o ON o.id = k.order_id"
        f"{where.replace('created_at', 'k.created_at')}{' AND' if where else ' WHERE'} k.status IN ('APPROVED', 'DENIED') "
        f"ORDER BY k.updated_at DESC LIMIT ?", args + [recent]).fetchall()

    approved, denied = by_status.get("APPROVED", 0), by_status.get("DENIED", 0)
    return {
        "window_days": days,
        "totals": {
            "approved": approved,
            "denied": denied,
            "pending": sum(by_status.get(s, 0) for s in PENDING),
            "escalated": by_status.get("ESCALATED", 0),
            "revoked": by_status.get("REVOKED", 0),
            "approval_rate": round(approved / (approved + denied), 3) if approved + denied else None,
        },
        "decided_by": split,
        "paid": {"total": round(paid["total"], 2), "autonomous": round(paid["auto"], 2),
                 "supervisor": round(paid["total"] - paid["auto"], 2)},
        "top_reasons": [dict(r) for r in reasons],
        "recent": [{**dict(r), "autonomous": bool(r["autonomous"])} for r in latest],
    }
