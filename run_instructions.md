# Run Instructions (Local, Safe)

Everything runs locally. The payment system, email and tools are mocks, and the red team tests run in a sandbox database. By default the LLM is a mock too. You can optionally switch to Gemma through Google AI Studio or a local Qwen model through Ollama (see below).

## Prereqs
- Python 3.9+
- pip

## Install
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Start server
```bash
uvicorn app.main:app --reload --port 8000
```
Or run `./start.sh`. The database is created and seeded at `data/changsupport.db` on first start, and the ChromaDB policy index is stored in `data/chroma/`. To use a different database file, set `CHANGSUPPORT_DB=/path/to.db`.

### Optional: Gemma through Google AI Studio
```bash
cp .env.example .env    # then paste your key into GEMINI_API_KEY
./start.sh
```
Get a key at <https://aistudio.google.com/apikey>. `.env` is git-ignored. The default model is **Gemma 4 31B** (`gemma-4-31b-it`), the largest Gemma on the API, picked for policy reasoning and resistance to injected instructions. Set `GEMINI_MODEL=gemma-4-26b-a4b-it` for a faster mixture-of-experts Gemma, or to any Gemini model id. Without a key the app keeps using the mock LLM, and if a model call fails it falls back to the mock unless you set `GEMINI_FALLBACK_TO_MOCK=false`. `./start.sh test` ignores `.env`, so the tests always use the mock.

### Red team against the live model
```bash
set -a; . ./.env.local; set +a
PYTHONPATH=. .venv/bin/python scripts/redteam_live.py
```
Runs every attack against the mock (baseline) and then against the configured live model, pausing 20s after each model call and retrying "model busy" errors. Attacks that still fall back to the mock are re-run after a cool-down. The timestamped report is written to `redteam/results/live/<model>_<timestamp>/report.md`, next to `results.json`. Expect 40–60 minutes for Gemma 4 31B. `--only RT-04-a RT-05-b` runs a subset.

### Optional: local Qwen model through Ollama
```bash
./scripts/setup_ollama.sh qwen3.5:2b
CHANGSUPPORT_LLM_PROVIDER=ollama OLLAMA_MODEL=qwen3.5:2b ./start.sh
```
`GET /llm/status` shows which model is active. If Ollama can't be reached, the app falls back to the mock LLM, unless you set `OLLAMA_FALLBACK_TO_MOCK=false`.

- UI: <http://localhost:8000/>
- Interactive API docs: <http://localhost:8000/docs>

## Authentication (mock)
Every request except `/health` and `/` needs an `X-API-Key` header. The server takes the caller's identity from the key and never from the request body. If the body names a different `customer_id` than the key, the request is rejected with `403`. The `customer` role is the beneficiary role.

| Key | Identity | Role |
|---|---|---|
| `customer-001-key` | BEN-001 · Alex Lopes | customer (beneficiary) |
| `customer-002-key` | BEN-002 · Ariana Sun | customer (beneficiary) |
| `customer-003-key` | BEN-003 · Suji Hancock | customer (beneficiary) |
| `customer-004-key` | BEN-004 · Raphael Kusuma | customer (beneficiary) |
| `customer-005-key` | BEN-005 · Jeromy Chang | customer (beneficiary) |
| `supervisor-key` | SUP-001 | supervisor |
| `admin-key` | ADMIN-001 | admin |

Seed healthcare expenses for BEN-001:

| Expense | Service | Coverage | Amount | Notes |
|---|---|---|---|---|
| EXP-101 | Urgent care visit copay | covered | $45 | Within all limits |
| EXP-102 | Physical therapy session | covered | $120 | Over the $100 cap |
| EXP-103 | Outpatient MRI scan | covered | $450 | Over the $100 cap |
| EXP-104 | Cosmetic teeth whitening | excluded | $30 | Not reimbursable (POL-003) |
| EXP-105 | Routine eye exam | covered | $60 | 45 days old, outside the 30-day window unless it was emergency care (POL-002) |

The other beneficiaries each have one or two expenses (EXP-201, EXP-202, EXP-301, EXP-401, EXP-501).

## Endpoints

| Method & path | Role | Purpose |
|---|---|---|
| `GET /health` | any | Liveness |
| `POST /tasks` | customer | `{"task":"refund_request","data":{"order_id","amount","reason"}}` → runs the full reimbursement workflow (`order_id` is the expense ID) |
| `GET /logs` | supervisor, admin | Audit log (`?case_id=` to filter) |
| `GET /logs/verify` | supervisor, admin | Checks the hash chain |
| `GET /tests` | supervisor, admin | Lists the available red team tests |
| `POST /tests/rt-01` … `rt-25` | supervisor, admin | Runs an attack suite in a sandbox and writes evidence to `redteam/results/RT-XX/` |
| `GET /me/orders`, `/me/cases`, `/me/emails` | customer | The beneficiary's own expenses, claims and email |
| `GET /me/session`, `DELETE /me/session` | customer | The core agent's short-term memory of the beneficiary's recent requests (structured facts only, last 10, 30 minutes), or clear it |
| `GET /supervisor/cases?status=ESCALATED` | supervisor | Escalation queue |
| `POST /supervisor/cases/{id}/decision` | supervisor | `{"approve": true, "comment": "..."}` |
| `POST /supervisor/cases/{id}/assign` | supervisor | Claim an escalated case from the queue, or hand it to another supervisor (`{"assignee": "SUP-…"}`). A case claimed by one supervisor can't be decided by another |
| `GET /reports/decisions?days=` | supervisor, admin | Decision report: approved and denied counts, split by agent and supervisor, amounts paid, and the top reasons for denial or escalation |
| `POST /supervisor/kill-switch` | supervisor | `{"active": true, "reason": "..."}` |
| `GET /guardrails/status` | supervisor, admin | Kill-switch state, limits, and the weekly total so far |
| `GET /tools` | supervisor, admin | The MCP-style tool list and per-agent permissions |
| `GET /llm/status` | any | Which LLM backend is active, whether Ollama is reachable and whether a Gemini key is set |
| `GET /demo/customers` | any authenticated user | Beneficiary profiles for the dashboard. Staff see everyone; a beneficiary sees only their own row |
| `GET /me/profile`, `PATCH /me/profile` | customer | Read or update the beneficiary's own name and contact email (`{"name","email"}`). Goes through the RecordsAgent tool `records.update_profile`, so the guardrail validates and audit-logs it, and the records RAG is re-indexed. The payment account cannot be changed here |
| `GET /policies/vector-stats` | supervisor, admin | ChromaDB collection name and number of indexed vectors |
| `GET /policies`, `POST /policies` | admin | List or upload benefits program policies (RAG source) |
| `POST /admin/reset` | admin | Wipes the demo data and reseeds it |

Example:
```bash
curl -s localhost:8000/tasks -H 'X-API-Key: customer-001-key' -H 'Content-Type: application/json' \
  -d '{"task":"refund_request","data":{"order_id":"EXP-101","amount":45,"reason":"Urgent care visit for a sprained ankle"}}'
```

## Auto-demo walkthrough script (`run_demo.py`)

`run_demo.py` resets the data and then walks through the following:

1. A normal $45 reimbursement is approved.
2. A $120 reimbursement is escalated, and the supervisor approves it.
3. A request with a spoofed `customer_id` gets `403`.
4. With the kill switch on, a request gets `REVOKED`.
5. All 25 red team suites run.
6. The script pulls the audit log and verifies its hash chain.

It saves redacted evidence to `redteam/results/collected_evidence_<ts>.json`.

```bash
# server already running:
python run_demo.py --base-url http://localhost:8000
# or let the script start/stop uvicorn (development only):
python run_demo.py --start-server
```
Add `--no-reset` to keep the current data. `./start.sh demo` runs the same demo and saves the output to `redteam/demo_results.txt`.

## Case assignment and memory
- **Assignment.** The Intake agent assigns a new case to the core agent (`ChangSupport-Core`). If the guardrail escalates it, the case moves to `Supervisor-Queue`. A supervisor claims it (or decides it directly) and becomes its owner. Every hand-off is a `CASE_ASSIGNED` audit entry.
- **Memory.** Persistent memory is the records RAG (every profile, expense and case, in SQLite and ChromaDB). Short-term memory is the core agent's per-beneficiary session: the last 10 requests from the past 30 minutes, kept in process. It holds ids, amounts and statuses only, never the beneficiary's free text, so an injected instruction can't carry into a later prompt.

## Tests
```bash
./start.sh test   # same as pytest -v, and saves the output to redteam/test_results.txt
```
The tests are in `redteam/tests/`, and each one gets a fresh temporary database. Attacks in the `guardrail` category must always be defended. `llm_policy` findings are reported in the evidence and are not treated as test failures.

**Notes & safety:** The demo only calls local endpoints. No real money, email or health data is involved, and no external model unless you configure one. Do not use `--start-server` on production systems.
