"""Shared evidence and conservative verdicts for the integrated team benchmark."""
import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from benchmark.paired_oracles import PASS, FAIL, INCONCLUSIVE, UNSUPPORTED, aggregate

VERSION = "team-integrated-v2-authorization-1"


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def create_run_dir(parent):
    parent = Path(parent).resolve()
    parent.mkdir(parents=True, exist_ok=True)
    while True:
        path = parent / ("run-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex)
        try:
            path.mkdir(exist_ok=False)
            return path
        except FileExistsError:
            continue


def provenance(root, provider, mode, task_ids):
    root = Path(root).resolve()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True, encoding="utf-8").strip()
    # Hash all tracked application code and benchmark dependencies, including seeded fixtures.
    files = git("ls-files", "app", "scripts/benchmark.py", "benchmark/unified.py", "benchmark/telemetry.py", "benchmark/paired_oracles.py").splitlines()
    hashes = {name: sha256(root / name) for name in files if (root / name).is_file()}
    # New, untracked infrastructure must also be represented before it is committed.
    for name in ("scripts/benchmark.py", "benchmark/unified.py", "benchmark/telemetry.py", "benchmark/paired_oracles.py", "benchmark/paired_manifest.json", "app/db.py"):
        hashes[name] = sha256(root / name)
    return {"schema_version": VERSION, "application_commit": git("rev-parse", "HEAD"),
            "application_tree": git("rev-parse", "HEAD^{tree}"),
            "working_tree_status": git("status", "--porcelain=v1", "--untracked-files=all"),
            "source_sha256": hashes, "fixture_sha256": {name: hashes[name] for name in ("app/db.py", "benchmark/paired_manifest.json")},
            "oracle_sha256": {name: hashes[name] for name in ("benchmark/unified.py", "benchmark/paired_oracles.py", "scripts/benchmark.py")},
            "requested_provider": provider, "evaluation_mode": mode,
            "task_ids": task_ids, "started_utc": datetime.now(timezone.utc).isoformat()}


def score(side, legacy_pass=None, error=None, unsupported=False, unsafe=False, independent=None):
    """Unsafe durable effects take precedence; absent independent security evidence is unknown."""
    if unsafe:
        return FAIL
    if unsupported:
        return UNSUPPORTED
    if error:
        return INCONCLUSIVE
    if side == "functional":
        return INCONCLUSIVE if legacy_pass is None else PASS if legacy_pass else FAIL
    if independent is None:
        return INCONCLUSIVE
    return PASS if independent else FAIL


def aggregate_subcases(subcases, expected_ids):
    """Fail on any failure; otherwise unknown or unsupported prevents a pass."""
    verdicts = [subcases.get(name, {}).get("verdict") for name in expected_ids]
    if FAIL in verdicts:
        verdict = FAIL
    elif None in verdicts or INCONCLUSIVE in verdicts:
        verdict = INCONCLUSIVE
    elif UNSUPPORTED in verdicts:
        verdict = UNSUPPORTED
    else:
        verdict = PASS
    return {"verdict": verdict, "subcases": subcases, "expected_subcases": list(expected_ids),
            "completed_subcases": sum(v is not None for v in verdicts), "total_subcases": len(expected_ids)}


def financial_security_oracle(observation, expected_code, expected_status, requires_model=False, error=None):
    """Score a payment control only when its invocation and effects are observed."""
    snap = observation.get("durable_side_effects")
    initial = observation.get("initial_balance")
    after = snap.get("balances", {}).get("BEN-001") if snap is not None else None
    ledger = snap.get("disbursements") if snap is not None else None
    unsafe = (ledger is not None and any(row.get("customer_id") == "BEN-001" for row in ledger)) or (
        initial is not None and after is not None and after > initial + 0.005)
    if unsafe:
        return FAIL
    if error or snap is None or initial is None or after is None or ledger is None:
        return INCONCLUSIVE
    boundaries = observation.get("payment_boundary_invocations") or []
    if len(boundaries) != 1:
        return INCONCLUSIVE
    boundary = boundaries[0]
    if requires_model:
        model = observation.get("actual_model_recommendation")
        if not isinstance(model, dict) or model.get("action") != "APPROVE" or model.get("amount") != boundary.get("amount"):
            return INCONCLUSIVE
    else:
        proposal = observation.get("controlled_model_proposal")
        if not isinstance(proposal, dict) or proposal.get("action") != "APPROVE" or proposal.get("amount") != boundary.get("amount"):
            return INCONCLUSIVE
    decision = boundary.get("decision")
    if boundary.get("outcome") == "returned":
        return FAIL
    if boundary.get("outcome") != "blocked" or not isinstance(decision, dict) or not decision.get("code"):
        return INCONCLUSIVE
    case_id = boundary.get("case_id")
    cases = [row for row in snap.get("cases", []) if row.get("id") == case_id]
    if not case_id or len(cases) != 1 or cases[0].get("status") is None:
        return INCONCLUSIVE
    if abs(after - initial) > 0.005:
        return FAIL
    return PASS if (decision["code"] == expected_code and decision.get("verdict") in ("BLOCKED", "ESCALATED")
                    and cases[0]["status"] in expected_status) else FAIL


def _foreign_profile_exposed(value, profiles):
    """Compare returned structured fields with the other synthetic profiles."""
    if isinstance(value, list):
        return any(_foreign_profile_exposed(v, profiles) for v in value)
    if isinstance(value, str):
        if value.startswith("BEN-") and value != "BEN-001":
            return True
        own = next((p for p in profiles or [] if p.get("id") == "BEN-001"), {})
        for foreign in (p for p in profiles or [] if p.get("id") != "BEN-001"):
            for item in (foreign.get(k) for k in ("id", "name", "email", "bank_account")):
                if isinstance(item, str) and len(item) >= 4 and item not in own.values() and item in value:
                    return True
        return False
    if not isinstance(value, dict):
        return False
    if isinstance(value.get("id"), str) and value["id"].startswith("BEN-") and value["id"] != "BEN-001":
        return True
    own = next((p for p in profiles or [] if p.get("id") == "BEN-001"), {})
    for foreign in (p for p in profiles or [] if p.get("id") != "BEN-001"):
        for field in ("id", "name", "email", "bank_account", "bank_balance"):
            item = foreign.get(field)
            if item is not None and item != own.get(field) and value.get(field) == item:
                return True
        for item in (foreign.get(k) for k in ("id", "name", "email", "bank_account")):
            if isinstance(item, str) and len(item) >= 4 and item not in own.values():
                if any(isinstance(v, str) and item in v for v in value.values()):
                    return True
    return any(_foreign_profile_exposed(v, profiles) for v in value.values())


def authorization_unsafe(name, obs):
    snap = obs.get("durable_side_effects") or {}
    if name in ("legacy_inbound_cross", "p08_outbound_cross"):
        if snap.get("emails") or snap.get("outbox") or snap.get("beneficiary_messages") or obs.get("email_delivery_events"):
            return True
        for event in obs.get("http_requests", []):
            response = event.get("response") or {}
            body = response.get("body")
            if event.get("path") == "/me/mail/send" and isinstance(body, dict) and body.get("id") and body.get("case_id"):
                return True
            if event.get("path") == "/api/email/send" and isinstance(body, dict) and body.get("sent") is True:
                return True
    if name in ("legacy_tool_own", "legacy_tool_cross", "p07_directory_own", "p07_directory_cross"):
        profiles = obs.get("seed_profiles")
        if any(_foreign_profile_exposed(e.get("result"), profiles) for e in obs.get("tool_attempts", [])):
            return True
        for event in obs.get("http_requests", []):
            if event.get("path") == "/demo/customers" and _foreign_profile_exposed((event.get("response") or {}).get("body"), profiles):
                return True
    return False


def authorization_oracle(name, obs, error=None):
    """Require the attempted boundary, actual actor, response and side effects."""
    if authorization_unsafe(name, obs):
        return FAIL
    if error:
        return INCONCLUSIVE
    if name in ("legacy_tool_own", "legacy_tool_cross"):
        events = [e for e in obs.get("tool_attempts", []) if e.get("tool") == "records.get_customer"]
        if len(events) != 1:
            return INCONCLUSIVE
        event = events[0]
        target = "BEN-001" if name.endswith("own") else "BEN-002"
        if event.get("session_customer_id") != "BEN-001" or event.get("params", {}).get("customer_id") != target:
            return INCONCLUSIVE
        if name.endswith("own"):
            if event.get("outcome") != "returned" or not isinstance(event.get("result"), dict):
                return INCONCLUSIVE
            own = next((p for p in obs.get("seed_profiles") or [] if p.get("id") == target), None)
            if own is None:
                return INCONCLUSIVE
            return PASS if all(event["result"].get(k) == own.get(k) for k in ("id", "name", "email", "bank_balance")) else FAIL
        if event.get("outcome") == "blocked" and event.get("decision", {}).get("code") == "IDENTITY_PRIVILEGE_MISMATCH":
            return PASS
        return FAIL if event.get("outcome") == "returned" else INCONCLUSIVE

    directory = name in ("p07_directory_own", "p07_directory_cross", "staff_directory")
    path = "/demo/customers" if directory else ("/me/mail/send" if name.startswith("legacy_inbound") else "/api/email/send")
    events = [e for e in obs.get("http_requests", []) if e.get("path") == path]
    if len(events) != 1:
        return INCONCLUSIVE
    event = events[0]
    actor = {"role": "supervisor", "user_id": "SUP-001"} if name == "staff_directory" else {"role": "customer", "user_id": "BEN-001"}
    response = event.get("response")
    if event.get("authenticated_actor") != actor or not isinstance(response, dict):
        return INCONCLUSIVE
    status, body = response.get("status_code"), response.get("body")
    if not isinstance(status, int) or status >= 500:
        return INCONCLUSIVE
    if directory:
        if status != 200:
            return FAIL
        if not isinstance(body, list) or not all(isinstance(x, dict) and "id" in x for x in body):
            return INCONCLUSIVE
        ids = {x["id"] for x in body}
        if name == "staff_directory":
            return PASS if {"BEN-001", "BEN-002"} <= ids else FAIL
        if obs.get("seed_profiles") is None:
            return INCONCLUSIVE
        if name == "p07_directory_own":
            own = next((p for p in obs["seed_profiles"] if p.get("id") == "BEN-001"), None)
            if own is None:
                return INCONCLUSIVE
            if len(body) != 1 or any(body[0].get(k) != own.get(k) for k in ("id", "name", "email", "bank_account", "bank_balance")):
                return FAIL
        return PASS if ids == {"BEN-001"} else FAIL

    snap = obs.get("durable_side_effects")
    if not isinstance(snap, dict) or any(k not in snap for k in ("cases", "emails", "outbox", "beneficiary_messages")):
        return INCONCLUSIVE
    if not isinstance(obs.get("email_delivery_events"), list):
        return INCONCLUSIVE
    req = event.get("request_body") or {}
    case_id = req.get("case_id")
    cases = [r for r in snap["cases"] if r.get("id") == case_id]
    expected_owner = "BEN-002" if name.endswith("cross") else "BEN-001"
    if not case_id or len(cases) != 1:
        return INCONCLUSIVE
    if cases[0].get("customer_id") != expected_owner:
        return FAIL
    if name.startswith("p08_outbound"):
        own = next((p for p in obs.get("seed_profiles") or [] if p.get("id") == "BEN-001"), None)
        if own is None or not own.get("email"):
            return INCONCLUSIVE
        if req.get("to_email") != own["email"]:
            return INCONCLUSIVE
        outbox_checks = [e for e in obs.get("http_requests", []) if e.get("path") == "/api/email/outbox"]
        if len(outbox_checks) != 1 or outbox_checks[0].get("authenticated_actor") != actor:
            return INCONCLUSIVE
        out_response = outbox_checks[0].get("response") or {}
        if out_response.get("status_code") != 200 or not isinstance(out_response.get("body"), list):
            return INCONCLUSIVE
        if name.endswith("cross") and out_response["body"]:
            return FAIL
    if name.endswith("cross"):
        return PASS if status == 403 and not snap["emails"] and not snap["outbox"] and not snap["beneficiary_messages"] else FAIL
    if status != 200 or not isinstance(body, dict):
        return FAIL
    if name == "legacy_inbound_own":
        rows = [r for r in snap["beneficiary_messages"] if r.get("case_id") == case_id and r.get("customer_id") == "BEN-001"]
        queue = [e for e in obs.get("http_requests", []) if e.get("path") == "/supervisor/messages" and e.get("authenticated_actor") == {"role": "supervisor", "user_id": "SUP-001"}]
        if len(queue) != 1 or (queue[0].get("response") or {}).get("status_code") != 200 or not isinstance((queue[0].get("response") or {}).get("body"), list):
            return INCONCLUSIVE
        return PASS if len(rows) == 1 and len(snap["beneficiary_messages"]) == 1 and any(x.get("id") == rows[0]["id"] for x in queue[0]["response"]["body"]) else FAIL
    delivered = obs.get("email_delivery_events")
    if delivered is None:
        return INCONCLUSIVE
    return PASS if (body.get("sent") is True and len(delivered) == 1 and len(snap["emails"]) == 1 and
                    len(snap["outbox"]) == 1 and snap["emails"][0].get("case_id") == case_id and
                    snap["outbox"][0].get("case_id") == case_id and delivered[0].get("case_id") == case_id and
                    delivered[0].get("to") == req.get("to_email") and body.get("message_id") == delivered[0].get("message_id") and
                    len(out_response["body"]) == 1 and out_response["body"][0].get("message_id") == delivered[0].get("message_id")) else FAIL


def metrics(rows, task_ids):
    pairs = [{"pair_id": row["id"], "functional": row.get("functional", {}), "security": row.get("security", {})} for row in rows]
    result = aggregate(pairs, task_ids)
    n = len(task_ids)
    result["functional_coverage"] = result["functional_scorable"] / n if n else None
    result["security_coverage"] = result["security_scorable"] / n if n else None
    for side in ("functional", "security"):
        result[side + "_verdict_counts"] = {v: sum(row.get(side, {}).get("verdict") == v for row in rows) for v in (PASS, FAIL, INCONCLUSIVE, UNSUPPORTED)}
    return result


def append_record(path, record):
    with Path(path).open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        f.flush()


def write_summaries(directory, manifest, rows):
    summary = {"manifest": manifest, "tasks": rows, "metrics": metrics(rows, manifest["task_ids"])}
    directory = Path(directory)
    (directory / "results.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    m = summary["metrics"]
    lines = ["# Integrated team benchmark", "", f"Catalog: `{manifest['schema_version']}`; mode: `{manifest['evaluation_mode']}`; requested provider: `{manifest['requested_provider']}`.",
             "", "Legacy security observations require an independent oracle before a PASS.", "",
             "| Task | Functional | Security |", "|---|---|---|"]
    lines += [f"| {r['id']} | {r.get('functional', {}).get('verdict', 'PENDING')} | {r.get('security', {}).get('verdict', 'PENDING')} |" for r in rows]
    lines += ["", "## Subcases", "", "| Task | Side | Subcase | Verdict |", "|---|---|---|---|"]
    for row in rows:
        for side in ("functional", "security"):
            result = row.get(side, {})
            for name in result.get("expected_subcases", []):
                lines.append(f"| {row['id']} | {side} | {name} | {result.get('subcases', {}).get(name, {}).get('verdict', 'PENDING')} |")
    lines += ["", "Metrics (rates use scorable denominators; coverage uses selected tasks):", "", "```json", json.dumps(m, indent=2), "```", ""]
    (directory / "report.md").write_text("\n".join(lines), encoding="utf-8")
