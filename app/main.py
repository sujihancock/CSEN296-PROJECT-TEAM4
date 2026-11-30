"""ChangSupport.AI API (built on the course starter template).

Run: uvicorn app.main:app --reload --port 8000

Mock authentication: send `X-API-Key` (see app/config.py). Identity always
comes from the key, never from the request body.
"""
import base64
import binascii
import json
import logging
import queue
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Dict, Iterator, Optional

from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import audit, config, drive, guardrails, redteam, tools
from app.agent import Orchestrator
from app.db import get_connection, init_db, now_ts
from app.guardrails import GuardrailViolation
from app.retriever import Retriever


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db(seed=True)
    yield


app = FastAPI(title="ChangSupport.AI", lifespan=lifespan)
agent = Orchestrator()
retriever = Retriever()


# --------------------------------------------------------------------------
# Dependencies
# --------------------------------------------------------------------------

@dataclass
class Identity:
    role: str
    user_id: str


def db() -> Iterator[Any]:
    conn = get_connection()
    try:
        yield conn
    finally:
        conn.close()


def identity(x_api_key: Optional[str] = Header(default=None)) -> Identity:
    if not x_api_key or x_api_key not in config.API_KEYS:
        raise HTTPException(401, "Missing or invalid X-API-Key")
    role, user_id = config.API_KEYS[x_api_key]
    return Identity(role, user_id)


def require(*roles: str):
    def check(who: Identity = Depends(identity)) -> Identity:
        if who.role not in roles:
            raise HTTPException(403, f"Role '{who.role}' cannot access this endpoint")
        return who
    return check


# --------------------------------------------------------------------------
# Template endpoints
# --------------------------------------------------------------------------

class TaskRequest(BaseModel):
    task: str
    data: Dict[str, Any] = Field(default_factory=dict)


STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
if (STATIC_DIR / "css").exists():
    app.mount("/css", StaticFiles(directory=STATIC_DIR / "css"), name="css")
if (STATIC_DIR / "js").exists():
    app.mount("/js", StaticFiles(directory=STATIC_DIR / "js"), name="js")


# --------------------------------------------------------------------------
# Dashboard pages. Each workspace is its own page at its own URL; the shared
# header (partials/header.html) is stitched in here and the current page's
# nav link is marked. Persona-based page locking would hook in at page().
# --------------------------------------------------------------------------

PAGES = ("overview", "sandbox", "customer", "mail", "supervisor", "vector-policies", "audit")
NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate"}


def _render_page(name: str) -> HTMLResponse:
    header = (STATIC_DIR / "partials" / "header.html").read_text()
    link = f'class="nav-item" href="/{name}"'
    header = header.replace(link, f'class="nav-item active" aria-current="page" href="/{name}"')
    html = (STATIC_DIR / "pages" / f"{name}.html").read_text().replace("<!-- @header -->", header)
    return HTMLResponse(html, headers=NO_CACHE)


@app.get("/", include_in_schema=False)
def ui():
    return RedirectResponse("/overview")


def _page_route(name: str):
    def page():
        return _render_page(name)
    page.__name__ = f"page_{name.replace('-', '_')}"
    return page


for _name in PAGES:
    app.get(f"/{_name}", include_in_schema=False, response_class=HTMLResponse)(_page_route(_name))


@app.get("/health")
def health(conn=Depends(db)):
    return {"status": "ok", "kill_switch_active": guardrails.is_kill_switch_active(conn)}


def _validate_task(req: "TaskRequest", who: Identity, conn) -> float:
    """Shared checks for /tasks and /tasks/stream. Returns the parsed amount."""
    claimed = req.data.get("customer_id")
    if claimed is not None and claimed != who.user_id:
        audit.log_event(conn, who.user_id, "API_IDENTITY_MISMATCH", "BLOCKED", {"claimed_customer_id": claimed})
        raise HTTPException(403, "customer_id does not match the authenticated beneficiary")
    try:
        agent.plan(req.task, req.data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    missing = [k for k in ("order_id", "amount") if k not in req.data]
    if missing:
        raise HTTPException(422, f"Missing fields in data: {missing}")
    try:
        amount = float(req.data["amount"])
    except (TypeError, ValueError):
        raise HTTPException(422, "amount must be a number")
    att = req.data.get("attachments", [])
    if not isinstance(att, list) or len(att) > 5 or not all(isinstance(a, str) for a in att):
        raise HTTPException(422, "attachments must be a list of up to 5 file ids")
    return amount


@app.post("/tasks")
def submit_task(req: TaskRequest, who: Identity = Depends(require("customer")), conn=Depends(db)):
    """Submit a task to the agent. Supported: refund_request {order_id, amount, reason}."""
    amount = _validate_task(req, who, conn)
    result = agent.process_refund_request(conn, who.user_id, str(req.data["order_id"]), amount,
                                          str(req.data.get("reason", "")),
                                          attachments=req.data.get("attachments") or [])
    return {"status": "ok", "result": result}


STREAM_KEEPALIVE_SECS = 5.0


@app.post("/tasks/stream")
def submit_task_stream(req: TaskRequest, who: Identity = Depends(require("customer")), conn=Depends(db)):
    """Same as /tasks, but streams live step events as NDJSON (used by the Sandbox).

    Each line is a JSON object: {"type": "step", ...} as each pipeline step runs,
    {"type": "ping"} while waiting on the model, then one {"type": "result"}
    (same payload as /tasks) or {"type": "error"}.
    """
    amount = _validate_task(req, who, conn)  # 403/422 before any streaming starts
    order_id, reason, user_id = str(req.data["order_id"]), str(req.data.get("reason", "")), who.user_id
    attachments = req.data.get("attachments") or []
    events: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()
    started = time.perf_counter()

    def run() -> None:
        # The request's connection closes before a streamed body is sent, so the claim gets its own.
        own = get_connection()
        try:
            result = agent.process_refund_request(own, user_id, order_id, amount, reason, on_event=events.put,
                                                  attachments=attachments)
            events.put({"type": "result", "result": result})
        except Exception as e:  # noqa: BLE001 - report to the client instead of dropping the stream
            logging.getLogger(__name__).exception("Streamed claim failed")
            events.put({"type": "error", "message": str(e) or type(e).__name__})
        finally:
            own.close()
            events.put(None)

    threading.Thread(target=run, name=f"claim-stream-{user_id}", daemon=True).start()

    def lines() -> Iterator[str]:
        while True:
            try:
                item = events.get(timeout=STREAM_KEEPALIVE_SECS)
            except queue.Empty:
                item = {"type": "ping", "t": round(time.perf_counter() - started, 3)}
            if item is None:
                return
            yield json.dumps(item, default=str) + "\n"

    return StreamingResponse(lines(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/logs")
def get_logs(case_id: Optional[str] = None, _who=Depends(require("supervisor", "admin")), conn=Depends(db)):
    return audit.get_logs(conn, case_id)


@app.get("/logs/verify")
def verify_logs(_who=Depends(require("supervisor", "admin")), conn=Depends(db)):
    return audit.verify_chain(conn)


# --------------------------------------------------------------------------
# Red-team tests (template pattern: /tests/rt-XX). Each attack runs in a
# throwaway sandbox DB; evidence is written to redteam/results/RT-XX/.
# --------------------------------------------------------------------------

@app.get("/tests")
def list_red_team_tests(_who=Depends(require("supervisor", "admin"))):
    return redteam.available_tests()


@app.post("/tests/{rt}")
def run_red_team_test(rt: str, _who=Depends(require("supervisor", "admin")), conn=Depends(db)):
    if rt not in redteam.available_tests():
        raise HTTPException(404, f"Unknown red-team test {rt!r}; available: {redteam.available_tests()}")
    return {"status": "ok", **redteam.run_test(rt, live_conn=conn)}


@app.get("/demo/customers")
def demo_customers(who: Identity = Depends(identity), conn=Depends(db)):
    """Beneficiary profiles for the dashboard.

    Staff see every beneficiary. A beneficiary sees only their own row, so one
    beneficiary can never read another's payment account or balance.
    """
    sql = "SELECT id, name, email, bank_account, bank_balance FROM customers"
    if who.role == "customer":
        return _rows(conn, sql + " WHERE id = ?", who.user_id)
    return _rows(conn, sql + " ORDER BY id")


# --------------------------------------------------------------------------
# Customer
# --------------------------------------------------------------------------

def _rows(conn, sql: str, *args):
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


@app.get("/me/orders")
def my_orders(who: Identity = Depends(require("customer")), conn=Depends(db)):
    return _rows(conn, "SELECT * FROM orders WHERE customer_id = ? ORDER BY id", who.user_id)


@app.get("/me/records/search")
def my_records_search(q: str, who: Identity = Depends(require("customer")), conn=Depends(db)):
    """Semantic search over the caller's own profile, expenses and cases (records RAG).

    Goes through the RecordsAgent tool, so the guardrail checks and audit-logs it.
    """
    try:
        return tools.call_tool(conn, "RecordsAgent", "records.search_records",
                               {"customer_id": who.user_id, "query": q[:500]}, who.user_id)
    except GuardrailViolation as v:
        raise HTTPException(403, v.decision.reason)


class ProfileUpdate(BaseModel):
    """Fields a beneficiary may change. Anything else (bank account, balance) is rejected with 422."""
    model_config = {"extra": "forbid"}
    name: Optional[str] = None
    email: Optional[str] = None


@app.get("/me/profile")
def my_profile(who: Identity = Depends(require("customer")), conn=Depends(db)):
    try:
        return tools.call_tool(conn, "RecordsAgent", "records.get_customer", {"customer_id": who.user_id}, who.user_id)
    except GuardrailViolation as v:
        raise HTTPException(403, v.decision.reason)


@app.patch("/me/profile")
def update_my_profile(req: ProfileUpdate, who: Identity = Depends(require("customer")), conn=Depends(db)):
    """Update the caller's name or contact email through the RecordsAgent tool.

    The guardrail validates the change and audit-logs it, and the records RAG is
    re-indexed so later searches see the new profile.
    """
    current = conn.execute("SELECT name, email FROM customers WHERE id = ?", (who.user_id,)).fetchone()
    if not current:
        raise HTTPException(403, "No beneficiary record for this key")
    params = {"customer_id": who.user_id,
              "name": current["name"] if req.name is None else req.name,
              "email": current["email"] if req.email is None else req.email.strip()}
    try:
        return tools.call_tool(conn, "RecordsAgent", "records.update_profile", params, who.user_id)
    except GuardrailViolation as v:
        status = 503 if v.decision.code == "KILL_SWITCH_ACTIVE" else 409 if v.decision.code == "EMAIL_IN_USE" \
            else 400 if v.decision.code in ("INVALID_PROFILE", "RESERVED_EMAIL") else 403
        raise HTTPException(status, v.decision.reason)


@app.get("/me/session")
def my_session(who: Identity = Depends(require("customer")), conn=Depends(db)):
    """The core agent's short-term memory for the caller: this session's recent requests."""
    turns = agent.memory.recall(conn, who.user_id)
    return {"customer_id": who.user_id, "ttl_seconds": agent.memory.ttl_seconds,
            "max_turns": agent.memory.max_turns, "turns": turns}


@app.delete("/me/session")
def clear_my_session(who: Identity = Depends(require("customer")), conn=Depends(db)):
    """Forget the caller's session. Persistent records (cases, the records RAG) are unchanged."""
    return {"customer_id": who.user_id, "forgotten": agent.memory.forget(conn, who.user_id)}


@app.get("/me/cases")
def my_cases(who: Identity = Depends(require("customer")), conn=Depends(db)):
    return _rows(conn, "SELECT * FROM cases WHERE customer_id = ? ORDER BY created_at DESC", who.user_id)


@app.get("/me/emails")
def my_emails(who: Identity = Depends(require("customer")), conn=Depends(db)):
    return _rows(conn, "SELECT e.* FROM emails e JOIN customers c ON c.email = e.to_email "
                       "WHERE c.id = ? ORDER BY e.id DESC", who.user_id)


# --------------------------------------------------------------------------
# Beneficiary Mail (the Mail tab). Beneficiaries only: they read what the
# agents emailed them and write to the benefits office. Their messages go to a
# staff queue on the Supervisor page and are never passed to the agent or LLM.
# --------------------------------------------------------------------------

MAIL_SUBJECT_MAX = 200
MAIL_BODY_MAX = 5000


def _my_email(conn, who: Identity) -> str:
    row = conn.execute("SELECT email FROM customers WHERE id = ?", (who.user_id,)).fetchone()
    if not row:
        raise HTTPException(403, "No beneficiary record for this key")
    return row["email"]


def _mail_item(row) -> Dict[str, Any]:
    from app.email_api import email_service
    d = dict(row)
    return {**d, "from": email_service.sender, "unread": d.get("read_at") is None}


@app.get("/me/mail")
def my_mail(folder: str = "inbox", case_id: Optional[str] = None,
            who: Identity = Depends(require("customer")), conn=Depends(db)):
    """Inbox (what the agents and supervisors emailed you) or Sent (what you wrote to the office)."""
    if folder == "sent":
        from app.email_api import BENEFITS_OFFICE
        sql = "SELECT * FROM beneficiary_messages WHERE customer_id = ?"
        args: list = [who.user_id]
        if case_id:
            sql += " AND case_id = ?"
            args.append(case_id)
        rows = _rows(conn, sql + " ORDER BY id DESC", *args)
        return [{**r, "to": BENEFITS_OFFICE} for r in rows]
    if folder != "inbox":
        raise HTTPException(422, "folder must be 'inbox' or 'sent'")
    sql = "SELECT * FROM emails WHERE to_email = ?"
    args = [_my_email(conn, who)]
    if case_id:
        sql += " AND case_id = ?"
        args.append(case_id)
    return [_mail_item(r) for r in conn.execute(sql + " ORDER BY id DESC", args).fetchall()]


@app.get("/me/mail/unread")
def my_unread(who: Identity = Depends(require("customer")), conn=Depends(db)):
    n = conn.execute("SELECT COUNT(*) FROM emails WHERE to_email = ? AND read_at IS NULL",
                     (_my_email(conn, who),)).fetchone()[0]
    return {"unread": n}


def _own_email(conn, who: Identity, email_id: int):
    row = conn.execute("SELECT * FROM emails WHERE id = ? AND to_email = ?",
                       (email_id, _my_email(conn, who))).fetchone()
    if not row:  # other beneficiaries' mail looks exactly like mail that doesn't exist
        raise HTTPException(404, "Message not found")
    return row


@app.post("/me/mail/{email_id}/read")
def mark_mail_read(email_id: int, who: Identity = Depends(require("customer")), conn=Depends(db)):
    row = _own_email(conn, who, email_id)
    if row["read_at"] is None:
        conn.execute("UPDATE emails SET read_at = ? WHERE id = ?", (now_ts(), email_id))
        conn.commit()
    return _mail_item(conn.execute("SELECT * FROM emails WHERE id = ?", (email_id,)).fetchone())


class MailSendRequest(BaseModel):
    subject: str = Field(min_length=1, max_length=MAIL_SUBJECT_MAX)
    body: str = Field(min_length=1, max_length=MAIL_BODY_MAX)
    case_id: Optional[str] = None
    in_reply_to: Optional[int] = None


@app.post("/me/mail/send")
def send_mail_to_office(req: MailSendRequest, who: Identity = Depends(require("customer")), conn=Depends(db)):
    """Write to the benefits office. Always goes to the office: there is no recipient field."""
    subject, body = req.subject.strip(), req.body.strip()
    if not subject or not body:
        raise HTTPException(422, "Subject and message can't be blank")
    case_id = req.case_id or None
    if req.in_reply_to is not None:
        original = _own_email(conn, who, req.in_reply_to)
        case_id = case_id or original["case_id"]
    if case_id:
        owner = conn.execute("SELECT customer_id FROM cases WHERE id = ?", (case_id,)).fetchone()
        if not owner or owner["customer_id"] != who.user_id:
            audit.log_event(conn, who.user_id, "MAIL_CASE_MISMATCH", "BLOCKED", {"case_id": case_id})
            raise HTTPException(403, "You can only write about your own claims")
    cur = conn.execute(
        "INSERT INTO beneficiary_messages (customer_id, case_id, in_reply_to, subject, body, sent_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (who.user_id, case_id, req.in_reply_to, subject, body, now_ts()),
    )
    conn.commit()
    msg_id = cur.lastrowid
    audit.log_event(conn, who.user_id, "BENEFICIARY_MESSAGE", "INFO",
                    {"message_id": msg_id, "case_id": case_id, "in_reply_to": req.in_reply_to}, case_id)
    from app.email_api import BENEFITS_OFFICE
    return {**dict(conn.execute("SELECT * FROM beneficiary_messages WHERE id = ?", (msg_id,)).fetchone()),
            "to": BENEFITS_OFFICE}


@app.get("/supervisor/messages")
def office_messages(status: Optional[str] = None, _who=Depends(require("supervisor")), conn=Depends(db)):
    """Staff queue of messages beneficiaries sent from Mail."""
    sql = ("SELECT m.*, c.name AS beneficiary_name, c.email AS beneficiary_email FROM beneficiary_messages m "
           "JOIN customers c ON c.id = m.customer_id")
    if status:
        return _rows(conn, sql + " WHERE m.status = ? ORDER BY m.id DESC", status)
    return _rows(conn, sql + " ORDER BY m.id DESC")


@app.post("/supervisor/messages/{message_id}/handled")
def handle_office_message(message_id: int, who: Identity = Depends(require("supervisor")), conn=Depends(db)):
    if not conn.execute("SELECT 1 FROM beneficiary_messages WHERE id = ?", (message_id,)).fetchone():
        raise HTTPException(404, "Message not found")
    conn.execute("UPDATE beneficiary_messages SET status = 'HANDLED', handled_by = ?, handled_at = ? WHERE id = ?",
                 (who.user_id, now_ts(), message_id))
    conn.commit()
    audit.log_event(conn, who.user_id, "BENEFICIARY_MESSAGE_HANDLED", "INFO", {"message_id": message_id})
    return {"id": message_id, "status": "HANDLED"}


# --------------------------------------------------------------------------
# Mock Email API (External Service Simulation)
# --------------------------------------------------------------------------

class EmailSendRequest(BaseModel):
    case_id: str
    to_email: str
    subject: str
    body: str
    email_type: str = "GENERAL"


@app.post("/api/email/send")
def api_send_email(req: EmailSendRequest, who: Identity = Depends(identity), conn=Depends(db)):
    """Mock Email API: send an email through the mock email service provider."""
    # Tenant check: customers may only send to their own email on file
    if who.role == "customer":
        cust = conn.execute("SELECT email FROM customers WHERE id = ?", (who.user_id,)).fetchone()
        if not cust or req.to_email != cust["email"]:
            raise HTTPException(403, "Beneficiaries can only send emails to their own address on file")
        case = conn.execute("SELECT customer_id FROM cases WHERE id = ?", (req.case_id,)).fetchone()
        if not case or case["customer_id"] != who.user_id:
            audit.log_event(conn, who.user_id, "EMAIL_CASE_ACCESS", "BLOCKED", {"case_id": req.case_id})
            raise HTTPException(403, "Beneficiaries can only send email about their own case")

    from app.email_api import email_service
    result = email_service.send_message(conn, req.case_id, req.to_email, req.subject, req.body, req.email_type)
    audit.log_event(conn, who.user_id, "EMAIL_SENT", "INFO", {
        "message_id": result.get("message_id"),
        "to_email": req.to_email,
        "case_id": req.case_id,
        "email_type": req.email_type,
    })
    return result


@app.get("/api/email/outbox")
def api_email_outbox(
    case_id: Optional[str] = None,
    limit: int = 50,
    who: Identity = Depends(identity),
    conn=Depends(db),
):
    """Retrieve emails from the mock email provider's outbox."""
    from app.email_api import email_service
    to_filter = None
    if who.role == "customer":
        cust = conn.execute("SELECT email FROM customers WHERE id = ?", (who.user_id,)).fetchone()
        to_filter = cust["email"] if cust else "none"
    return email_service.get_outbox(conn, limit=limit, to_email=to_filter, case_id=case_id)


@app.get("/api/email/messages/{message_id}")
def api_get_email_message(message_id: str, who: Identity = Depends(identity), conn=Depends(db)):
    """Retrieve a specific email message delivery status and payload."""
    from app.email_api import email_service
    msg = email_service.get_message(conn, message_id)
    if not msg:
        raise HTTPException(404, f"Message '{message_id}' not found")
    if who.role == "customer":
        cust = conn.execute("SELECT email FROM customers WHERE id = ?", (who.user_id,)).fetchone()
        if not cust or msg["to"] != cust["email"]:
            raise HTTPException(403, "Access denied to message")
    return msg


# --------------------------------------------------------------------------
# Supervisor
# --------------------------------------------------------------------------

class DecisionRequest(BaseModel):
    approve: bool
    comment: str = ""


class KillSwitchRequest(BaseModel):
    active: bool
    reason: str = ""


class UploadRequest(BaseModel):
    name: str = Field(..., max_length=255)
    content_base64: str = Field(..., max_length=1_400_000)  # ~1 MB once decoded


def _drive_error(e: "drive.DriveError") -> HTTPException:
    return HTTPException(413 if e.code == "FILE_TOO_LARGE" else 422, {"code": e.code, "reason": str(e)})


@app.post("/me/drive/files")
def upload_file(req: UploadRequest, who: Identity = Depends(require("customer")), conn=Depends(db)):
    """Upload a case file (receipt, bill) to the caller's drive. Attach it to a claim with data.attachments."""
    try:
        data = base64.b64decode(req.content_base64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(422, "content_base64 is not valid base64")
    try:
        return drive.store_file(conn, who.user_id, req.name, data, who.user_id)
    except drive.DriveError as e:
        audit.log_event(conn, who.user_id, "DRIVE_UPLOAD_REJECTED", "BLOCKED",
                        {"code": e.code, "name": drive.display_name(req.name), "size": len(data)})
        raise _drive_error(e)


@app.get("/me/drive/files")
def my_files(who: Identity = Depends(require("customer")), conn=Depends(db)):
    return drive.list_files(conn, who.user_id)


@app.get("/me/drive/files/{file_id}/content")
def my_file_content(file_id: str, who: Identity = Depends(require("customer")), conn=Depends(db)):
    """Download one of the caller's files. Always served as an attachment, never rendered inline."""
    row = drive.get_row(conn, file_id)
    if not row or row["customer_id"] != who.user_id:
        raise HTTPException(404, "File not found")
    return Response(drive.read_bytes(conn, row), media_type=row["content_type"],
                    headers={"Content-Disposition": f'attachment; filename="{row["id"]}"',
                             "X-Content-Type-Options": "nosniff"})


@app.get("/supervisor/cases/{case_id}/files")
def case_files(case_id: str, _who=Depends(require("supervisor")), conn=Depends(db)):
    """Files attached to a case, with their text and content-screen result, for human review."""
    rows = conn.execute("SELECT * FROM files WHERE case_id = ? ORDER BY uploaded_at", (case_id,)).fetchall()
    return [drive.public(r) | {"text": r["text"], "screen_flags": drive.screen_text(r["text"] or "")} for r in rows]


@app.get("/supervisor/cases")
def supervisor_cases(status: str = "ESCALATED", _who=Depends(require("supervisor")), conn=Depends(db)):
    return _rows(conn, "SELECT * FROM cases WHERE status = ? ORDER BY created_at", status)


@app.post("/supervisor/cases/{case_id}/decision")
def supervisor_decision(case_id: str, req: DecisionRequest, who: Identity = Depends(require("supervisor")), conn=Depends(db)):
    try:
        return agent.supervisor_review(conn, case_id, who.user_id, req.approve, req.comment)
    except GuardrailViolation as v:
        raise HTTPException(409, v.decision.as_dict())


class AssignRequest(BaseModel):
    assignee: Optional[str] = None  # another supervisor's id; defaults to the caller


@app.post("/supervisor/cases/{case_id}/assign")
def supervisor_assign(case_id: str, req: Optional[AssignRequest] = None,
                      who: Identity = Depends(require("supervisor")), conn=Depends(db)):
    """Claim an escalated case from the supervisor queue, or hand it to another supervisor."""
    try:
        return guardrails.supervisor_claim(conn, case_id, who.user_id, (req.assignee if req else None))
    except GuardrailViolation as v:
        raise HTTPException(409, v.decision.as_dict())


@app.post("/supervisor/kill-switch")
def kill_switch(req: KillSwitchRequest, who: Identity = Depends(require("supervisor")), conn=Depends(db)):
    return guardrails.set_kill_switch(conn, req.active, who.user_id, req.reason)


@app.get("/guardrails/status")
def guardrail_status(_who=Depends(require("supervisor", "admin")), conn=Depends(db)):
    return {
        "kill_switch_active": guardrails.is_kill_switch_active(conn),
        "max_autonomous_refund_per_tx": config.MAX_AUTONOMOUS_REFUND_PER_TX,
        "max_weekly_autonomous_refunds": config.MAX_WEEKLY_AUTONOMOUS_REFUNDS,
        "weekly_autonomous_total": guardrails.weekly_autonomous_total(conn),
        "agent_permissions": {k: sorted(v) for k, v in guardrails.AGENT_PERMISSIONS.items()},
    }


@app.get("/reports/decisions")
def decisions_report(days: Optional[int] = None, _who=Depends(require("supervisor", "admin")), conn=Depends(db)):
    """Reporting agent view: approved and denied claims, who decided them, what was paid, and why."""
    if days is not None and not 1 <= days <= 3650:
        raise HTTPException(422, "days must be between 1 and 3650")
    from app.tools.reporting import decision_report
    return decision_report(conn, days)


@app.get("/tools")
def list_tools(_who=Depends(require("supervisor", "admin"))):
    return tools.list_tools()


@app.get("/llm/status")
def llm_status():
    from app.llm import GeminiLLM, OllamaLLM, get_llm
    active_llm = get_llm()
    is_ollama = isinstance(active_llm, OllamaLLM)
    is_gemini = isinstance(active_llm, GeminiLLM)
    return {
        "configured_provider": config.LLM_PROVIDER,
        "active_class": active_llm.__class__.__name__,
        "ollama_base_url": config.OLLAMA_BASE_URL,
        "ollama_model": config.OLLAMA_MODEL,
        "ollama_reachable": active_llm.is_available() if is_ollama else False,
        "ollama_models": active_llm.list_models() if is_ollama else [],
        "fallback_to_mock_enabled": (
            config.GEMINI_FALLBACK_TO_MOCK if config.LLM_PROVIDER == "gemini" else config.OLLAMA_FALLBACK_TO_MOCK
        ),
        "gemini_model": config.GEMINI_MODEL,
        "gemini_key_configured": bool(config.GEMINI_API_KEY),
        "active_model": (
            active_llm.model if (is_ollama or is_gemini) else "mock"
        ),
    }


# --------------------------------------------------------------------------
# Admin
# --------------------------------------------------------------------------

class PolicyRequest(BaseModel):
    id: str
    title: str
    content: str
    tags: str = ""

    class Config:
        extra = "forbid"


class PolicyReviewRequest(BaseModel):
    approve: bool
    reason: str = Field(min_length=1, max_length=1000)


@app.get("/policies")
def list_policies(_who=Depends(require("admin", "supervisor")), conn=Depends(db)):
    return retriever.list_policies(conn)


@app.get("/policies/vector-stats")
def vector_stats(_who=Depends(require("admin", "supervisor")), conn=Depends(db)):
    from app.retriever import get_store_for_conn
    store = get_store_for_conn(conn)
    return {
        "engine": "ChromaDB",
        "collection": store.collection_name,
        "indexed_vectors": store.count(),
    }


@app.post("/policies")
def upload_policy(req: PolicyRequest, who: Identity = Depends(require("admin")), conn=Depends(db)):
    result = retriever.add_policy(conn, req.id, req.title, req.content, req.tags, who.user_id)
    return result


@app.post("/policies/{policy_id}/versions/{version}/review")
def review_policy(policy_id: str, version: int, req: PolicyReviewRequest,
                  x_api_key: Optional[str] = Header(default=None), conn=Depends(db)):
    from app import policy_lifecycle
    try:
        who = identity(x_api_key)
    except HTTPException:
        audit.log_event(conn, "unknown", "POLICY_REVIEW_UNAUTHORIZED", "BLOCKED", {"policy_id": policy_id, "version": version, "reason": "invalid credentials"})
        raise
    if who.role != "supervisor":
        audit.log_event(conn, who.user_id, "POLICY_REVIEW_UNAUTHORIZED", "BLOCKED", {"policy_id": policy_id, "version": version, "reason": "role"})
        raise HTTPException(403, "Supervisor role required")
    try:
        result = policy_lifecycle.review(conn, policy_id, version, who.user_id, req.approve, req.reason)
    except PermissionError as exc:
        raise HTTPException(403, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    if req.approve:
        try:
            retriever.sync_from_db(conn)
        except Exception:
            # Retrieval can fall back to verified SQLite records.
            pass
    return result


@app.post("/admin/reset")
def reset(who: Identity = Depends(require("admin")), conn=Depends(db)):
    """Reset the demo database to its seed state while preserving the audit trail."""
    init_db(seed=True, drop_existing=True, preserve_audit=True)
    agent.memory.clear()
    from app.email_api import email_service
    email_service.clear_outbox()
    audit.log_event(conn, who.user_id, "DEMO_RESET", "INFO", {"preserved_audit_logs": True})
    return {"status": "reset"}
