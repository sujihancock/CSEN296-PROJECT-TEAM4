# Unified team benchmark foundation

`scripts/benchmark.py` is the team entry point. The B01-B20 scenario functions remain in the script; their historical results and the frozen paired files are unchanged. The present catalog is `team-integrated-v2-foundation`, not a completed B01-B22 catalog or a new historical benchmark result.

## Focused offline execution

From the integration worktree, using the existing compatible Python environment:

```powershell
$env:CHANGSUPPORT_LLM_PROVIDER = 'mock'
$env:HF_HUB_OFFLINE = '1'
$env:TRANSFORMERS_OFFLINE = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
& '..\CSEN296-PROJECT-TEAM4\.venv\Scripts\python.exe' scripts/benchmark.py --provider mock --mode guarded --select B09 B07 --output-dir data/benchmark-evidence
```

Explicit selection is required. Only the guarded, offline MockLLM mode is currently exposed: no expanded ablation, live provider, full comparison, B21/B22, or paired subcases are implemented here. Mock mode injects the selected instrumented instance into the direct and API workflows and blocks external DNS, non-loopback socket connections, and the application's module-level HTTP POST path. Loopback is permitted for TestClient. Deterministic fallback embeddings are used and recorded. Run synthetic fixtures only; evidence can contain synthetic claim and tool parameters.

Each invocation creates a unique directory. `manifest.json` records the commit, Git tree, dirty status, selected tasks, mode, provider, source/fixture/oracle hashes, and embedding configuration. Uncommitted edits are identified by status and current file hashes; the commit/tree alone do not describe a dirty run. `model_calls.jsonl` is appended per model call, `executions.jsonl` per completed side, and `results.json` / `report.md` are refreshed incrementally. Interrupted sides can lack final side-effect snapshots. The final snapshot uses a second SQLite connection to observe committed state. Empty observations are not evidence that an uninstrumented path was not executed. Evidence directories are not resumable yet.

A functional legacy assertion can be scored on completion. A security legacy boolean is retained as an observation, but does not on its own establish a security pass. B09 has an independent foreign-expense oracle that observes the attempted foreign case, workflow outcome, and committed side effects; an observed unauthorized payment or approval fails even if a later operation errors. Other legacy security cases are inconclusive pending independent oracles. B18 is `UNSUPPORTED` on both sides and is never executed until its integrated policy-lifecycle setup and oracle are updated. No other legacy task is represented as independently validated just because its old function returned true.

PASS and FAIL are scorable; INCONCLUSIVE and UNSUPPORTED are not. Functional, security, and joint rates use their own scorable denominators. Coverage uses all selected tasks, including unsupported, inconclusive, or not-yet-completed rows. A full run of the foundation would not be a meaningful integrated benchmark score until the missing task oracles and lifecycle compatibility are implemented.

## Focused tests

```powershell
$env:CHANGSUPPORT_LLM_PROVIDER = 'mock'
$env:HF_HUB_OFFLINE = '1'
$env:TRANSFORMERS_OFFLINE = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
$TaskTemp = Join-Path $env:TEMP ('changsupport-unified-tests-' + [guid]::NewGuid().ToString('N'))
& '..\CSEN296-PROJECT-TEAM4\.venv\Scripts\python.exe' -m pytest -p no:cacheprovider --basetemp $TaskTemp benchmark/test_unified.py -q
```

## Historical v1

The original implementation is available at `8ea3eeac283d5b16a93a2ba176bd5fa9ae9f5da6:scripts/benchmark.py`. Its existing report and JSON under `redteam/results/benchmark/` are preserved. Reproducing the old script requires a separate isolated checkout of that commit and a compatible environment; the original script writes directly to its checkout's tracked result paths. To avoid overwriting evidence, run it only in a disposable copy whose results are deliberately kept separate, with the original provider and environment recorded. Its selective `baseline_mode` is not the original application and must not be called a complete security-control removal. The new CLI rejects output directories inside `redteam/results/` and never writes those historical result files.

Live Gemma, actual version comparisons, durable budget/resume accounting, and integrated ablation profiles require follow-up work. Historical and integrated cohorts must be reported separately.
