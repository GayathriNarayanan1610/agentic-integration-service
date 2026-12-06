# Agentic Integration Service

**An LLM agent that takes action across enterprise systems - with the guardrails that make it trustworthy.**

This is API-led integration, the kind of work I did for years in MuleSoft except now an
LLM decides *which* systems to call and *in what order*. The model plans; it isn't a hard-coded
flow. On top of that I added the controls an agent actually needs before a business will let it
touch production systems: **idempotency, retries with backoff, human-in-the-loop on risky
actions, and a full audit log of every decision and tool call.**

I've spent ~8 years building and operating integrations on MuleSoft and Azure, and the failure
modes here aren't theoretical duplicate writes on retried deliveries, transient 5xx/429s from
downstream APIs, and "who approved this?" audit gaps are exactly the things that page you at 2am.
This project puts an agent in the orchestrator seat and keeps those controls in place.

---

## The workflow

When a support request arrives, the agent:

1. **Looks up the customer** in the CRM (tool #1, read).
2. **Enriches the company** via an external API to get firmographics + an estimated account value (tool #2, read).
3. **Decides a priority** based on that value.
4. **Creates a ticket** in the tracking system (tool #3, write) — **escalating to a human for approval when the account value is above a threshold.**

The LLM chooses each step via tool/function calling. Nothing about the sequence is hard-coded.

`agent` = the LLM. `tools` = safe reads. `approval` = the gated write that can pause for a human.

<img width="1832" height="527" alt="image" src="https://github.com/user-attachments/assets/85fcfa00-3aa6-46c9-abdd-ec6d1d674c17" />

<img width="1830" height="802" alt="image" src="https://github.com/user-attachments/assets/1b9dda58-2d15-4209-83d7-6102bdaa3fc6" />

<img width="1828" height="552" alt="image" src="https://github.com/user-attachments/assets/abbe9c4c-4a7f-45f8-ba5b-5adbff44fbb9" />

<img width="1796" height="556" alt="image" src="https://github.com/user-attachments/assets/e89568c4-e6f6-488c-964c-4a95f3982f86" />

<img width="1848" height="470" alt="image" src="https://github.com/user-attachments/assets/62e03da6-75bc-4c57-b9bd-9f13029238c8" />

<img width="1773" height="623" alt="image" src="https://github.com/user-attachments/assets/666c16b0-d419-4d06-9405-a91e501679b4" />

---

## The enterprise twist (the part that matters)

| Guardrail | How it's implemented | Where |
|---|---|---|
| **Idempotency** | `tickets` table has a `UNIQUE(idempotency_key)`; create uses `INSERT … ON CONFLICT DO NOTHING` and returns the original row. The key is **derived on the server** from the request's `external_id` and the action name; any key the model sends is ignored, so the LLM can neither cause nor bypass a duplicate. Runs are idempotent too: `agent_runs.external_id` is UNIQUE, so re-submitting a request returns the existing run. | `app/idempotency.py`, `app/runs.py`, `app/services/tickets.py` |
| **Typed tool contracts** | Every tool declares a Pydantic input model (`extra="forbid"`, enums, bounds) and an output model. LLM arguments are validated *before* any system is called or any human is asked to approve. All tools return one `ToolResult` envelope with a stable `error_code` and a `retryable` flag. | `app/agent/contracts.py`, `app/agent/executor.py` |
| **Tool registry** | Each tool states its side effect (read/write), risk, owner system, timeout and approval policy in one place. Routing reads the registry: any write, or any unknown tool, takes the stricter approval path. Per-tool timeouts are enforced. | `app/agent/registry.py` |
| **Crash recovery** | Runs hold a lease in `agent_runs`. On startup, runs still `running` with an expired lease are treated as orphaned and resumed from their last checkpoint (or restarted from the stored request if they crashed before the first one). A human decision is recorded *before* the graph resumes, so a crash after approval never re-asks the human. | `app/recovery.py`, `app/runner.py` |
| **Retries w/ backoff** | All external calls are wrapped with exponential backoff + jitter (tenacity). **Transient** faults (timeouts, 5xx, 429) retry; **permanent** ones (4xx) fail fast instead of hammering a broken endpoint. | `app/retry.py` |
| **Human-in-the-loop** | High-value ticket creation pauses the graph with LangGraph's `interrupt()` and waits for an explicit approve/reject before acting. The approval is a durable DB record, not just in-memory state. | `app/agent/graph.py`, `app/services/tickets.py` |
| **Audit log** | Every step — LLM decision, each tool call with inputs/outputs, approval requested/resolved, ticket created — is appended to an `audit_events` table and emitted as structured JSON logs. | `app/audit.py` |

A real run's audit trail (high-value account, approved) looks like this:

```
run_started
llm_decision
tool_call [lookup_customer] → tool_result [lookup_customer]
llm_decision
tool_call [enrich_company]  → tool_result [enrich_company]
llm_decision
approval_requested [create_ticket]
run_paused
approval_resolved  [create_ticket]
tool_call [create_ticket]   → tool_result [create_ticket]
llm_final
run_completed
```

---

## Stack

- **Python** + **LangGraph** for the agent (explicit graph, so I control the HITL gate and audit hooks).
- **Azure OpenAI** as the model — this plays to my Azure background. Set `LLM_MODE=azure` + the `AZURE_OPENAI_*` vars.
- **FastAPI** exposes the agent as a service.
- **Postgres** is the ticket system of record (also holds the audit log and approval queue).
- **Docker / docker-compose** packages it.

It also ships a **deterministic `mock` LLM mode** (the default) that walks the same
lookup → enrich → create path with no credentials and no network. Being able to run and test the
whole agent offline is a genuine production asset — CI doesn't need a live model, and reviewers
can run it in one command.

---

## Run it

### Option A - Docker 

```bash
cp .env.example .env
docker compose up --build
# API on http://localhost:8000  (defaults to LLM_MODE=mock)
```

### Option B - local

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# point DATABASE_URL at a Postgres, then:
uvicorn app.main:app --reload
```

### Try it

```bash
# Low-value account (globex.com) → auto-creates, no approval
curl -s localhost:8000/agent/runs -H 'content-type: application/json' -d '{
  "support_request": {"external_id":"sr-1001","customer_id":"C-2002",
                      "subject":"Login fails","message":"500 errors on login"}}'

# High-value account (acme.io) → returns status "awaiting_approval" + a run_id
curl -s localhost:8000/agent/runs -H 'content-type: application/json' -d '{
  "support_request": {"external_id":"sr-1002","customer_id":"C-1001",
                      "subject":"Outage","message":"Production is down"}}'

# Approve it (use the run_id from the previous response)
curl -s localhost:8000/agent/runs/<RUN_ID>/approve -H 'content-type: application/json' \
  -d '{"approved":true,"approver":"ops-lead@corp","note":"VIP, proceed"}'

# Inspect the full audit trail / the human queue
curl -s localhost:8000/agent/runs/<RUN_ID>/audit
curl -s localhost:8000/agent/approvals
```

Re-send either request with the **same `external_id`** and you'll get the **same ticket back** —
that's the idempotency guarantee.

### Demo data

| customer_id | domain | estimated value | path |
|---|---|---|---|
| `C-2002` | globex.com | 2,500 | auto-creates |
| `C-3003` | initech.co | 18,000 | needs approval |
| `C-1001` | acme.io | 50,000 | needs approval |

Threshold is `HIGH_VALUE_THRESHOLD` (default 10,000).

---

## API

| Method | Path | Purpose |
|---|---|---|
| POST | `/agent/runs` | Start a run from a support request (idempotent on `external_id`) |
| GET | `/agent/runs/{run_id}` | Current status: `running`, `awaiting_approval`, `completed`, `failed` |
| POST | `/agent/runs/{run_id}/approve` | Approve/reject a paused high-value action (409 if already decided) |
| GET | `/agent/runs/{run_id}/audit` | Full audit trail for a run |
| GET | `/agent/approvals` | Pending approvals (the human queue) |
| GET | `/tickets/{ticket_id}` | Fetch a ticket |
| GET | `/healthz`, `/readyz` | Liveness / readiness |

---

## Tests

```bash
pip install -r requirements.txt
pytest -q
```

56 tests, in five groups:

- **Contracts and routing** (`test_contracts_unit.py`, no DB): bad tool arguments rejected before
  execution (unknown priority, negative value, extra fields, injection-shaped ids), registry
  completeness, routing by side effect, per-tool timeouts, error classification.
- **Guardrails** (`test_guardrails_unit.py`): approval threshold, priority rule, transient vs
  permanent retry classification.
- **End-to-end** (`test_integration_mock.py`): auto-create, approve, reject, re-submit,
  double approval (409), unknown customer, run status.
- **Duplicate execution** (`test_duplicates.py`): 10 simultaneous submissions of one request give
  1 run and 1 ticket; 5 simultaneous approvals give one 200, four 409s and 1 ticket; model-supplied
  idempotency keys are ignored.
- **Crash recovery matrix** (`test_recovery.py`): the run is killed at each of 6 crash points
  (`app/faults.py`) across low-value, high-value-approved and high-value-rejected runs (12 cases).
  The service is then restarted — new pool, checkpointer and graph — and recovery runs. Each case
  checks: run completed, exactly one ticket (zero if rejected), one approval request, one
  decision, and the human never asked twice. pytest prints the matrix:

```
PASS  high_approved  crash=after_ticket_insert  path=resume_with_recorded_decision  tickets=1  re-asked=False
...
recovered correctly: 12/12
```

`scripts/chaos_smoke.sh` does the same with a real `kill -9` of a running uvicorn process.

The DB tests need Postgres. They use `DATABASE_URL` if set, boot a throwaway Postgres via
`pgserver` if installed, and otherwise skip.

---

## Project structure

```
app/
  main.py            FastAPI app + endpoints
  config.py          settings (mock|azure, threshold, retry knobs)
  runner.py          drives a run and keeps agent_runs in step with the graph
  runs.py            agent_runs repository: register, transitions, leases
  recovery.py        resumes runs orphaned by a crash
  idempotency.py     server-side idempotency keys
  faults.py          crash-point injection for recovery tests
  agent/
    graph.py         LangGraph: agent → tools|approval → agent; interrupt() for HITL
    registry.py      tool metadata: side effect, risk, owner, timeout, approval policy
    contracts.py     Pydantic input/output models + ToolResult envelope
    executor.py      validate → timeout → classify errors, for every tool call
    tools.py         the 3 tool implementations
    llm.py           Azure OpenAI provider + deterministic mock planner
    prompts.py       system prompt
  services/
    crm.py           tool #1 (mock dataset, HubSpot-ready)
    enrichment.py    tool #2 (mock, pluggable real API)
    tickets.py       tool #3 — idempotent create + approval records
  retry.py           exponential-backoff retry policy
  audit.py           append-only audit trail
  policy.py          pure, testable business rules
  models.py / db.py  SQLAlchemy async models + engine
tests/               contracts, guardrails, end-to-end, duplicates, crash-recovery matrix
scripts/chaos_smoke.sh  kill -9 recovery check against a live server
Dockerfile, docker-compose.yml, requirements.txt, .env.example
```
