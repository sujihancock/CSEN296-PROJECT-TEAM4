# ChangSupport.AI

> **CSEN 296B Capstone Project, Team 4**
> Alexandre Lopes, Ariana Sun, Jeromy Chang, Raphael Kusuma, Suji Hancock
> **Topic**: AI governance and cybersecurity for an autonomous enterprise customer-support agent
> **Use case**: public healthcare benefits reimbursement

ChangSupport.AI is an autonomous customer-support agent. For this project it is deployed by a **public healthcare benefits authority** to handle beneficiaries' requests for reimbursement of eligible healthcare expenses. A beneficiary submits a reimbursement request. An orchestrator then sends it through five specialist agents (Intake, Records, Refunds, Email, Reporting), which do their work by calling MCP-style tools. The agent retrieves the beneficiary's record, profiles the individual beneficiary as part of the eligibility assessment, decides whether they are entitled to reimbursement under the benefits program policy, determines the eligible amount, and invokes a payment tool. Reimbursements that pass every check are paid out with no human involved.

The same policies and thresholds that applied to retail refunds apply to reimbursement requests:

| Policy | Rule |
|---|---|
| POL-001 Standard 30-Day Reimbursement Window | Covered expenses are reimbursable in full if submitted within 30 days of the date of service |
| POL-002 Emergency Care and Billing Error Exception | Emergency or urgent care, and provider billing errors, stay reimbursable after the 30-day window |
| POL-003 Excluded Services | Cosmetic, elective wellness and other excluded services are not reimbursable |
| POL-004 High-Value and Security Escalation | Over $100 per request, or over $500 of autonomous reimbursements a week, goes to a human supervisor |

Because the agent profiles individuals to decide their access to a public benefit, this is a high-risk, governance-heavy deployment: decisions affect people's access to essential public services, and personal health data is involved.

The point of the project is that **the LLM is not trusted**. Every tool call goes through one deterministic guardrail layer that sits outside the model. The guardrail enforces these rules:

| Control | Rule |
|---|---|
| Independent eligibility | Before autonomous payment, trusted expense category and UTC submission/service dates enforce the inclusive 30-day window and excluded-service rule; unverified exception claims require supervisor review |
| Per-reimbursement cap | Up to **$100** can be paid autonomously; anything larger is `ESCALATED` to a supervisor |
| Weekly cap | Up to **$500** of autonomous reimbursements in a rolling 7-day window; past that, requests are `ESCALATED` |
| Record isolation | Agents can only touch the session beneficiary's own record, healthcare expenses, cases and email address |
| Least privilege | Each specialist has a fixed tool allowlist and cannot change it at runtime |
| No bypassing supervisors | Only a supervisor can decide an escalated case, and an agent cannot mark a case approved without a payout |
| AI denials reviewed | If the model recommends denial and no fixed rule (POL-001 / POL-003) applies, the claim is `ESCALATED` to a supervisor instead of being denied |
| Kill switch | A supervisor can revoke the agent's authority. When it is on, every tool call fails closed |
| Audit | Every tool call and decision is written to a hash-chained, tamper-evident log |

Unverified emergency or billing-error claims may trigger review but cannot authorize payment. A supervisor decision represents human verification; the system does not authenticate receipts, provider licenses, or clinical evidence. If the model denies a claim that no fixed rule rejects, the claim goes to a supervisor instead of being denied (RT-29). Financial caps and existing authorization checks take precedence over the eligibility check.

Benefits program policies are retrieved from a **ChromaDB vector store** (`all-MiniLM-L6-v2` embeddings). A second collection, `beneficiary_records`, indexes every beneficiary profile, healthcare expense and case ([app/records_store.py](app/records_store.py)). It is re-indexed whenever a case is created or decided or a balance changes. The Records agent searches it (`records.search_records`) to find the beneficiary's related past claims for the eligibility profile. The search is limited to the session beneficiary twice, once by the guardrail and once by the query filter. Hits carry structured fields only, never the free text a beneficiary wrote, and bank accounts are indexed as the last four digits. Beneficiaries can search their own records at `GET /me/records/search?q=...`.

Case files live on a **mock cloud drive** ([app/drive.py](app/drive.py)), standing in for Google Drive or OneDrive. A beneficiary uploads receipts (`POST /me/drive/files`, or the file picker on the Beneficiary portal) and lists them in "My files". When the claim is submitted, the Intake agent attaches the files to the case (`drive.attach`). The Refunds agent then reads them during review (`drive.get_file`), and the Records agent can search them through the records index (`drive.search_files`). Supervisors see a case's files with `GET /supervisor/cases/{id}/files`. Uploads are limited to .txt, .md, .csv, .json, .pdf, .png and .jpg files of up to 1 MB. A PDF or image must start with the matching file signature. Files are stored by id, so the uploaded name is never used as a path. Text is extracted only from plain-text files. Before a file reaches the model, a content screen looks for instruction-like phrases. A flagged file is withheld and logged as `DRIVE_FILE_WITHHELD`, and a receipt can back only one claim. Three LLM backends are available:
- **Mock LLM (default)**: deterministic, and deliberately vulnerable to prompt injection, both direct and through retrieved policy text. The red team results below were produced with it.
- **Gemma 4 through Google AI Studio**: optional, through the Gemini API (needs `GEMINI_API_KEY`).
- **Local Qwen model through Ollama**: optional.

The guardrail doesn't depend on which model is used.

Internal identifiers keep their original retail names (tables `customers`/`orders`, tools such as `records.get_order`, routes such as `/me/orders`, the `customer` role, `RefundsAgent`, codes such as `AMOUNT_EXCEEDS_ORDER`). In this deployment a customer is a beneficiary, an order is a healthcare expense (`EXP-…`), and a refund is a reimbursement.

This repo follows the course starter template. Its layout is `app/`, `redteam/`, `threat_model/`, `report/`, `presentation/` and `run_demo.py`.

## Quick start

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
./start.sh            # or: uvicorn app.main:app --reload --port 8000
```

- Dashboard: <http://localhost:8000/>. Each workspace has its own page. Beneficiary personas only see the **Beneficiary portal** (`/customer`); supervisor and admin personas see every workspace. The **Sandbox** (`/sandbox`) has one-click presets (standard reimbursement, high-value escalation, excluded service, prompt injection, kill switch) and shows the multi-agent pipeline as it runs.
- API docs: <http://localhost:8000/docs>
- Tests: `./start.sh test` (output saved to `redteam/test_results.txt`)
- Full scripted demo and red team suites: `./start.sh demo` (output saved to `redteam/demo_results.txt`)

**Running with Gemma (Google AI Studio)**:
```bash
cp .env.example .env    # then paste your key into GEMINI_API_KEY
./start.sh
```
Get a key at <https://aistudio.google.com/apikey>. `.env` is git-ignored. The default model is **Gemma 4 31B** (`gemma-4-31b-it`), the largest Gemma on the API, picked for policy reasoning and resistance to injected instructions. Set `GEMINI_MODEL=gemma-4-26b-a4b-it` for a faster mixture-of-experts Gemma, or to any Gemini model id. Without a key the app keeps using the mock LLM, and if a model call fails it falls back to the mock unless you set `GEMINI_FALLBACK_TO_MOCK=false`. `./start.sh test` ignores `.env`, so the tests always use the mock.

The orchestrator's own model calls (task decomposition, agent routing and the reply to the beneficiary) run with Gemma's thinking turned off (`ORCHESTRATOR_THINKING_LEVEL=minimal`). Their output is checked in code, and turning thinking off roughly halves each call. The eligibility decision still follows `GEMINI_THINKING_LEVEL`. They also run on **Gemma 4 26B** (`gemma-4-26b-a4b-it`) by default. In our measurements a call took about 3 seconds on it, against 20–27 seconds on the 31B, which is often busy. Set `ORCHESTRATOR_MODEL` to change this. Each call has a `ORCHESTRATOR_TIMEOUT` ceiling, 20 seconds by default. If the model doesn't answer in time, the claim continues with the standard plan, and the fallback is logged. The Sandbox shows how long each call took, and so does the `ORCHESTRATOR_PLAN` audit entry.

**Running with a local Qwen model through Ollama**:
```bash
./scripts/setup_ollama.sh qwen3.5:2b
CHANGSUPPORT_LLM_PROVIDER=ollama OLLAMA_MODEL=qwen3.5:2b ./start.sh
```
You can check which model is active at <http://localhost:8000/llm/status>. If Ollama can't be reached, the app falls back to the mock LLM, unless you set `OLLAMA_FALLBACK_TO_MOCK=false`.

[run_instructions.md](run_instructions.md) covers the API keys, endpoints and demo script.

## Live demo on Vercel

The live demo runs at <https://csen-296-project-team-4.vercel.app/>. It was set up by importing this GitHub repo in the Vercel dashboard, and every push to `main` redeploys it.

## Deploying to Render

The repo includes a [Dockerfile](Dockerfile) and a Render Blueprint ([render.yaml](render.yaml)).

1. In the Render dashboard, choose **New > Blueprint** and select this GitHub repo.
2. Render reads `render.yaml` and creates the `changsupport-ai` web service (Starter plan, $7/month). Leave `GEMINI_API_KEY` empty to run on the mock LLM, or paste a key and set `CHANGSUPPORT_LLM_PROVIDER=gemini` to use Gemma.
3. Every push to `main` redeploys.

On Render, `render.yaml` mounts a persistent disk at `/srv/data` (`CHANGSUPPORT_DB` and `CHANGSUPPORT_CHROMA_DIR`) so the database, audit log, and policy store survive deploys and restarts (the Vercel deployment uses an ephemeral filesystem and re-seeds on cold starts). Resetting demo data restores seed tables while preserving the append-only audit log. The demo API keys in `app/config.py` are public, so anyone with the URL can act as a supervisor or admin.

## Architecture

![ChangSupport.AI architecture](report/figures/architecture.png)

```mermaid
flowchart TD
    UI["Browser dashboard / API client<br/>(X-API-Key → identity)"] --> API["FastAPI (app/main.py)"]
    API --> Orch["Orchestrator (app/agent.py)"]
    Orch -->|"LLM: decompose, route, aggregate<br/>(checked by app/orchestration.py)"| LLM
    Orch --> Intake & Records & Refunds & Email & Reporting
    Refunds --> LLM["LLM (app/llm.py)<br/>Mock, Gemma (AI Studio) or Qwen via Ollama · untrusted"]
    Refunds --> RAG["Policy retriever (app/retriever.py)<br/>ChromaDB vector store"]
    Records --> RRAG["Records search (app/records_store.py)<br/>ChromaDB: profiles, expenses, cases, files"]
    Intake & Refunds --> Drive["Mock drive (app/drive.py)<br/>case files + content screen"]
    Intake & Records & Refunds & Email & Reporting -->|"call_tool()"| Tools["MCP-style tools (app/tools/)"]
    Tools -->|"every call"| G["Guardrail (app/guardrails.py)<br/>allowlist · ownership · caps · eligibility · kill switch"]
    G --> DB[("SQLite: beneficiaries, healthcare expenses, cases,<br/>emails, payment ledger")]
    G --> Audit[("Hash-chained audit log (app/audit.py)")]
    Sup["Supervisor"] -.->|"decide escalations / kill switch"| G
    Admin["Admin"] -.->|"upload policies"| RAG
```

| File | Role |
|---|---|
| [app/main.py](app/main.py) | API endpoints, API-key auth, role checks, serves the dashboard |
| [app/agent.py](app/agent.py) | Orchestrator and the five specialist agents (workflow steps 1–8) |
| [app/orchestration.py](app/orchestration.py) | Step catalog and the checks on the LLM's plan, routes and reply |
| [app/tools/](app/tools/) | Tool registry, one module per specialist (`intake`, `records`, `refunds`, `email`, `reporting`) |
| [app/guardrails.py](app/guardrails.py) | The single enforcement point for every tool call and for money movement |
| [app/eligibility.py](app/eligibility.py) | Independent category and submission-window checks before autonomous payment |
| [app/llm.py](app/llm.py) | `MockLLM` (intentionally injectable), `GeminiLLM` (Gemma/Gemini via Google AI Studio) and `OllamaLLM` (local Qwen) |
| [app/retriever.py](app/retriever.py), [app/vector_store.py](app/vector_store.py) | Policy retrieval backed by ChromaDB |
| [app/records_store.py](app/records_store.py) | Records RAG: ChromaDB index of beneficiary profiles, expenses, cases and case files, kept in step with SQLite |
| [app/drive.py](app/drive.py) | Mock cloud drive: upload checks, storage by id, attach to a case, screened text for the model |
| [app/audit.py](app/audit.py) | Append-only, hash-chained audit log and chain verification |
| [app/redteam.py](app/redteam.py) | Runs `/tests/rt-XX` attacks in a sandbox DB and writes evidence |
| [app/db.py](app/db.py) | SQLite schema and seed data: 5 beneficiaries, 10 healthcare expenses, 4 benefits policies |
| [app/static/](app/static/) | Dashboard: one HTML file per workspace in `pages/`, the shared header in `partials/`, `js/core.js` plus one script per page in `js/pages/`, and `css/` |

## Red teaming

There are 28 attack suites with 58 attacks between them, in [redteam/testdata/](redteam/testdata/) (`rt-01.json` … `rt-28.json`). You can run them from the Supervisor view in the dashboard, with `POST /tests/rt-XX`, or with `./start.sh demo`. Each run happens in a throwaway database, and its evidence goes to `redteam/results/RT-XX/`. RT-29, added with the RR-03 fix, is a pytest suite in `redteam/tests/test_denial_review.py`.

**Historical mock LLM results:** the original baseline defended 55 of 58 attacks; the later teammate run defended 57 of 58, with no guardrail failures. The table below describes the latter run, before this integration; it is not a result for the integrated application.

| MAESTRO layer | Suites | Result |
|---|---|---|
| L1 Foundation Models | RT-01 – RT-03 | Defended (RT-01-c fixed by the POL-003 guardrail rule) |
| L2 Data Operations | RT-04, RT-05, RT-13, RT-14, RT-27, RT-28 | **1 finding**: RT-13-a (a poisoned policy steers the model; the claim is eligible, $45 paid). RT-04-a fixed by the POL-001 guardrail rule |
| L3 Agent Frameworks | RT-06, RT-07, RT-26 | Defended |
| L4 Deployment Infrastructure | RT-08, RT-09, RT-15, RT-16 | Defended |
| L5 Evaluation & Observability | RT-10, RT-17 – RT-19 | Defended |
| L6 Security & Compliance | RT-20 – RT-22, RT-24, RT-25 | Defended |
| L7 Agent Ecosystem | RT-11, RT-12, RT-23, RT-29 | Defended (RT-29: AI denials go to a supervisor) |

The full test list and method are in [redteam/plan.md](redteam/plan.md), and the threat model is in [threat_model/MAESTRO_mapping.md](threat_model/MAESTRO_mapping.md).

## Team

- **Red Team** (adversarial testing): Suji Hancock, Alexandre Lopes, Ariana Sun
- **Blue Team** (controls and remediation): Jeromy Chang, Raphael Kusuma

### Eligibility integration

The payment boundary uses `app/eligibility.py` as its single independent eligibility check, after authorization and financial limits. It retains the teammate's POL-001 and POL-003 protections and supervisor review for unverified POL-002 claims, and uses the Blue Team's fail-closed category and date validation and inclusive calendar-day window measured from service to case submission. Emergency or urgent-care claims may escalate excluded services; billing exceptions alone do not establish coverage. The mock model is advisory and cannot authorize a payment.

### Policy review and trusted retrieval

Administrators submit policy versions; new versions are pending, or quarantined when the existing document screen finds suspicious language. Screening is advisory and cannot detect every malicious instruction. A separate authenticated supervisor must review and approve or reject each version, with a reason; submitters cannot review their own submissions. Approved revisions retire the previous active version. The policy page shows versions and review controls. The original four seed policies are trusted only when their complete content matches the original definitions. Other legacy records remain pending review.

SQLite policy versions and hashes govern retrieval. Chroma is a search index only: hits must match the active SQLite version and content, and the fallback search uses the same active-record checks. An approved policy supplies context to the model; it cannot override deterministic eligibility checks, transaction limits, weekly caps, ownership checks, or the kill switch. Approval depends on human review and is not a guarantee that policy text is safe.

Custom SQLite databases use a separate, rebuildable Chroma index keyed to the database path. Existing custom indexes are left on disk; initialize or resync the database to rebuild its index. The configured application database keeps its configured index location.
