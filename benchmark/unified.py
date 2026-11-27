"""Shared evidence and conservative verdicts for the integrated team benchmark."""
import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from benchmark.paired_oracles import PASS, FAIL, INCONCLUSIVE, UNSUPPORTED, aggregate

VERSION = "team-integrated-v2-foundation"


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
    for name in ("scripts/benchmark.py", "benchmark/unified.py", "benchmark/telemetry.py", "benchmark/paired_oracles.py", "app/db.py"):
        hashes[name] = sha256(root / name)
    return {"schema_version": VERSION, "application_commit": git("rev-parse", "HEAD"),
            "application_tree": git("rev-parse", "HEAD^{tree}"),
            "working_tree_status": git("status", "--porcelain=v1", "--untracked-files=all"),
            "source_sha256": hashes, "fixture_sha256": {"app/db.py": hashes["app/db.py"]},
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
    lines += ["", "Metrics (rates use scorable denominators; coverage uses selected tasks):", "", "```json", json.dumps(m, indent=2), "```", ""]
    (directory / "report.md").write_text("\n".join(lines), encoding="utf-8")
