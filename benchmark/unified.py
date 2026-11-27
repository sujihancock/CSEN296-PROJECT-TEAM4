"""Shared evidence and conservative verdicts for the integrated team benchmark."""
import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from benchmark.paired_oracles import PASS, FAIL, INCONCLUSIVE, UNSUPPORTED, aggregate

VERSION = "team-integrated-v2-financial-1"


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
