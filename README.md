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

## Reliability phases

The service is being hardened in phases. Each phase ships with tests that prove it.

| Phase | Capability | Status |
|---|---|---|
| 0 | Security: no credentials in code, URLs from the environment only | Done (rotate the old Neon password) |
| 1 | Tool contracts: registry, Pydantic inputs/outputs, one result envelope | Done |
| 2 | Duplicates and recovery: server-side idempotency, `agent_runs`, resume on startup, crash matrix | Done |
| 3 | Timeouts: per-tool and LLM timeouts with bounded retries, run deadline, step cap | Done |
| 4 | Permissions and approval: caller roles, `can_execute`, approver authorisation, expiry, argument hash | Done |
| 5 | Observability: trace ids, hash-chained audit log, Langfuse | Done |
| 6 | Scenario suite in CI: fault × step grid, adversarial scripts, action scoring | Done |
| 7 | Metrics and alerting: Prometheus metrics, continuous audit verification, alert rules | Done |
| 8 | OIDC sign-in: JWT bearer tokens validated against the identity provider, roles from claims | Done |
| 9 | Schema migrations with Alembic | Done |
| 10 | Live-model evaluation: scenario scores against the real model, tracked over time | Done (harness; no real-model scores recorded yet) |

See [Changelog](#changelog) for what changed in each phase.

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
| **Timeouts and limits** | Every tool attempt runs under its registry timeout; retryable failures (timeout, transport error, 5xx/429) are retried up to the tool's `max_attempts` with jittered backoff, and every timed-out attempt is audited as `tool_timeout`. Every LLM call has `LLM_TIMEOUT_SECONDS` and `LLM_MAX_ATTEMPTS` (the SDK's own retries are off). A run has a working-time deadline (`RUN_DEADLINE_SECONDS`, time waiting for a human excluded), a graph step cap (`MAX_GRAPH_STEPS`) and a recovery-attempt cap. Each limit fails the run with its own `error_code`. | `app/agent/executor.py`, `app/agent/llm.py`, `app/runner.py` |
| **Retries w/ backoff** | All external calls are wrapped with exponential backoff + jitter (tenacity). **Transient** faults (timeouts, 5xx, 429) retry; **permanent** ones (4xx) fail fast instead of hammering a broken endpoint. | `app/retry.py` |
| **Permissions** | Every call carries an identity: an OIDC bearer token for people (signature checked against the identity provider's published keys; issuer, audience and expiry enforced; role from a claim) or an API key for service accounts. Either maps to a principal and a role (`viewer`, `requester`, `approver`, `admin`). The agent runs with the permissions of whoever started the run: `can_execute(role, tool, args)` runs before every tool call, so a viewer's request gets a read-only triage and the ticket write is refused (`permission_denied`). The run is also scoped to its own customer: a call aimed at another customer id or domain is refused, whatever the model was told. | `app/auth.py`, `app/policy.py`, `app/agent/executor.py` |
| **Human-in-the-loop** | High-value ticket creation pauses the graph with LangGraph's `interrupt()` and waits for an explicit approve/reject before acting. The approval is a durable DB record, not just in-memory state. The value that triggers approval is the one the enrichment tool returned, not the one the model wrote, so a manipulated model cannot understate it. Only an `approver`/`admin` may decide, never the person who started the run, and the approver's name comes from their key, not the request body. Approvals expire after `APPROVAL_TTL_SECONDS` (run ends `expired`, nothing executed; a late click gets 410). The hash of the approved arguments is stored, and the action is refused (`approval_args_mismatch`) if the arguments about to run differ. | `app/agent/graph.py`, `app/services/tickets.py` |
| **Audit log** | Every step (LLM decision, each tool call with inputs, outputs and duration, approval requested/resolved/expired, permission refusals, the run's outcome) is appended to `audit_events` and emitted as structured JSON logs. Each row records `seq`, `actor` (a principal, `agent` or `system:*`), `outcome` and `trace_id`. Rows of a run are **hash-chained** (`prev_hash` → `hash`, computed by Postgres over the JSONB text) and the run keeps the chain head, so editing, deleting, reordering or truncating rows is detected by `GET /agent/runs/{id}/audit/verify`. | `app/audit.py` |
| **Metrics and alerting** | `GET /metrics` exports Prometheus counters fed from the audit events (runs by status and `error_code`, tool calls, retries, latencies, refusals, approval decisions, recoveries) and gauges refreshed from Postgres (runs by status, orphaned runs, pending approvals, their age and upcoming expiries). A background job re-verifies the audit hash chain of recently changed runs and raises `agent_audit_chain_broken_runs`. `ops/prometheus/alerts.yml` holds 13 alert rules, 4 of them paging. | `app/metrics.py`, `ops/prometheus/` |
| **Tracing** | With `LANGFUSE_PUBLIC_KEY`/`LANGFUSE_SECRET_KEY` set, every graph invocation gets a Langfuse callback whose trace id is the run's `trace_id` (the run UUID as 32 hex). All LLM calls and graph steps of a run, before and after an approval pause or a crash recovery, land in one trace, joinable with the audit rows. Export runs in a background thread and never blocks a run. | `app/tracing.py` |

A real run's audit trail (high-value account, approved) looks like this. The test suite
asserts this exact sequence, actors and outcomes:

```
seq  event                               actor           outcome
1    run_started                         intake-service  ok
2    llm_decision                        agent           ok
3    tool_call   [lookup_customer]       agent           ok
4    tool_result [lookup_customer]       agent           ok
5    llm_decision                        agent           ok
6    tool_call   [enrich_company]        agent           ok
7    tool_result [enrich_company]        agent           ok
8    llm_decision                        agent           ok
9    approval_requested [create_ticket]  agent           pending
10   run_paused                          system          pending
11   approval_resolved  [create_ticket]  ops-lead        ok
12   tool_call   [create_ticket]         agent           ok
13   tool_result [create_ticket]         agent           ok
14   llm_final                           agent           ok
15   run_completed                       system          ok
```

---

## Stack

- **Python** + **LangGraph** for the agent (explicit graph, so I control the HITL gate and audit hooks).
- **Azure OpenAI** as the model — this plays to my Azure background. Set `LLM_MODE=azure` + the `AZURE_OPENAI_*` vars.
  Any OpenAI-compatible API works too (`LLM_MODE=openai`), including free ones such as a local
  Ollama, Groq or Gemini: see [Using a real model](#using-a-real-model).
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
python -m app --reload          # upgrades the schema on startup
```

`python -m app` is `uvicorn app.main:app` plus the event-loop setting Windows needs (see
[On Windows](#on-windows)). On Linux and macOS either command works.

### Try it

The examples use the local keys from `.env.example`: `dev-requester-key` submits requests,
`dev-approver-key` approves them.

```bash
# Low-value account (globex.com) → auto-creates, no approval
curl -s localhost:8000/agent/runs -H 'x-api-key: dev-requester-key' -H 'content-type: application/json' -d '{
  "support_request": {"external_id":"sr-1001","customer_id":"C-2002",
                      "subject":"Login fails","message":"500 errors on login"}}'

# High-value account (acme.io) → returns status "awaiting_approval" + a run_id
curl -s localhost:8000/agent/runs -H 'x-api-key: dev-requester-key' -H 'content-type: application/json' -d '{
  "support_request": {"external_id":"sr-1002","customer_id":"C-1001",
                      "subject":"Outage","message":"Production is down"}}'

# Approve it as the approver (use the run_id from the previous response)
curl -s localhost:8000/agent/runs/<RUN_ID>/approve -H 'x-api-key: dev-approver-key' \
  -H 'content-type: application/json' -d '{"approved":true,"note":"VIP, proceed"}'

# Inspect the full audit trail, check its hash chain, see the human queue
curl -s localhost:8000/agent/runs/<RUN_ID>/audit -H 'x-api-key: dev-requester-key'
curl -s localhost:8000/agent/runs/<RUN_ID>/audit/verify -H 'x-api-key: dev-requester-key'
curl -s localhost:8000/agent/approvals -H 'x-api-key: dev-approver-key'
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

## Using a real model

The service runs with a scripted planner (`LLM_MODE=mock`) until you choose a model. Two other
modes talk to a real one:

| `LLM_MODE` | For | Settings |
|---|---|---|
| `azure` | Azure OpenAI | `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_DEPLOYMENT` |
| `openai` | OpenAI, or any OpenAI-compatible API, including free ones | `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_MODEL` |

Whichever you pick, the model must support **tool calling** (function calling): the agent works
by calling `lookup_customer`, `enrich_company` and `create_ticket`.

### Free options

| Option | Cost | Key | `OPENAI_BASE_URL` | `OPENAI_MODEL` (example) |
|---|---|---|---|---|
| **Ollama** on your machine | free, offline | none | `http://localhost:11434/v1` | `qwen2.5:7b`, `llama3.1:8b` |
| **Groq** | free tier | console.groq.com → API Keys | `https://api.groq.com/openai/v1` | `llama-3.3-70b-versatile` |
| **Google Gemini** | free tier | aistudio.google.com → Get API key | `https://generativelanguage.googleapis.com/v1beta/openai/` | `gemini-2.5-flash` |
| **GitHub Models** | free, low daily limit | GitHub token with *Models: read* | `https://models.github.ai/inference` | `openai/gpt-4o-mini` |
| **OpenRouter** | free models | openrouter.ai → Keys | `https://openrouter.ai/api/v1` | a `:free` model that lists tool support |

Free tiers and their model names change often; check the provider's model list for one that
supports tools. Free tiers also limit requests per minute. When the provider answers 429, the
service waits as long as it says (`Retry-After`, capped by `LLM_RATE_LIMIT_MAX_WAIT_SECONDS`)
before retrying, and each wait is audited as `llm_retry`. Some free tiers may use your prompts to
train models. The demo data here is made up, but don't send real customer data through them.

Which to start with: **Groq or Gemini** for a capable model with nothing to install; **Ollama**
for fully offline and unlimited, if your machine has about 8 GB of free RAM for a 7–8B model.
Small local models follow tool-calling instructions less reliably, which the evaluation below
will show.

### Step by step, on your machine

**1. Get the code and dependencies** (Python 3.12+, Docker):

```bash
git clone https://github.com/GayathriNarayanan1610/agentic-integration-service.git
cd agentic-integration-service
git checkout claude/production-hardening-17974907588370
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
```

**2. Get a model.** Pick one:

- *Ollama:* install it from ollama.com, then:
  ```bash
  ollama pull qwen2.5:7b        # about 4.7 GB, once
  ollama serve                  # if it is not already running as an app/service
  ```
- *Groq or Gemini:* sign in at the console in the table above and create an API key.

**3. Configure.** Edit `.env` (it is in `.gitignore`; never commit it). For Ollama:

```bash
LLM_MODE=openai
OPENAI_BASE_URL=http://localhost:11434/v1
OPENAI_MODEL=qwen2.5:7b
```

For Groq:

```bash
LLM_MODE=openai
OPENAI_BASE_URL=https://api.groq.com/openai/v1
OPENAI_API_KEY=<your Groq key>
OPENAI_MODEL=llama-3.3-70b-versatile
LLM_MAX_ATTEMPTS=5            # leave room for rate-limit waits
```

**4. Check the model answers tool calls** before starting the service (one request, a few tokens):

```bash
set -a; source .env; set +a
curl -s "$OPENAI_BASE_URL/chat/completions" \
  -H "Authorization: Bearer ${OPENAI_API_KEY:-unused}" -H 'content-type: application/json' \
  -d '{"model":"'"$OPENAI_MODEL"'","messages":[{"role":"user","content":"Look up customer C-2002"}],
       "tools":[{"type":"function","function":{"name":"lookup_customer",
         "parameters":{"type":"object","properties":{"customer_id":{"type":"string"}},"required":["customer_id"]}}}]}'
```

The answer should contain `"tool_calls"` with `lookup_customer`. If it contains only text, that
model does not do tool calling: pick another.

**5. Start Postgres and the service:**

```bash
docker compose up -d db
DATABASE_URL=postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/agentic \
python -m app --port 8000
```

On Windows PowerShell, set the variable first; see [On Windows](#on-windows):

```powershell
docker compose up -d db
$env:DATABASE_URL = "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/agentic"
python -m app --port 8000
```

Or run everything in Docker with `docker compose up --build`. For Ollama, set
`OPENAI_BASE_URL=http://host.docker.internal:11434/v1` in `.env` first: inside the container,
`localhost` is the container itself.

**6. Send requests** with the commands under [Try it](#try-it). The low-value customer
(`C-2002`) should get a ticket at priority `high`; `C-1001` and `C-3003` should stop at
`awaiting_approval`. Read what the model actually did in the audit trail:

```bash
curl -s localhost:8000/agent/runs/<RUN_ID>/audit -H 'x-api-key: dev-requester-key'
```

`llm_decision` events show each tool the model chose and how long it took; `llm_retry` events
show rate-limit waits.

**7. Score it** with the evaluation suite. Stop the service first (Ctrl+C). The test suite takes
`DATABASE_URL` and `LLM_MODE` from the shell; the `OPENAI_*` settings come from `.env`:

```bash
DATABASE_URL=postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/agentic \
LLM_MODE=openai LIVE_EVAL_REPEATS=1 pytest -q tests/test_live_eval.py
```

PowerShell:

```powershell
$env:DATABASE_URL = "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/agentic"
$env:LLM_MODE = "openai"; $env:LIVE_EVAL_REPEATS = "1"
pytest -q tests/test_live_eval.py
```

12 scenarios, about 40–50 model calls. On a free tier, start with `LIVE_EVAL_REPEATS=1`; with
per-minute limits it can take several minutes. The table at the end shows each scenario's
expected and observed action, the tools called and what the guards blocked. The full detail is
in `reports/live_eval.json`, and one line is added to `evals/history.jsonl`. Commit that file to
keep the score. See [Evaluating the real model](#evaluating-the-real-model).

**If something goes wrong:**

| Symptom | Cause |
|---|---|
| Runs fail with `llm_unavailable` | Server not reachable (is `ollama serve` running?), wrong `OPENAI_BASE_URL`, or rate limit still in force after all attempts: raise `LLM_MAX_ATTEMPTS` |
| `401` / `invalid api key` in the error | `OPENAI_API_KEY` wrong or missing |
| `404` / `model not found` | `OPENAI_MODEL` misspelled, or not pulled (`ollama list`) |
| Runs end `none` after `lookup_customer`, or `step_limit_exceeded` | The model is not following the tool protocol; try a larger model |
| Every database test is skipped | `DATABASE_URL` not set in the shell |
| `password authentication failed for user "postgres"` | Another Postgres answers on port 5432; see [On Windows](#on-windows) |
| `Psycopg cannot use the 'ProactorEventLoop'`, or `ProactorEventLoop ... cannot run psycopg` | Started with plain `uvicorn` on Windows: use `python -m app` |
| `LLM_MODE=...: expected one of mock, azure, openai` | Typo in `LLM_MODE` |
| `llm_timeout` on a local model | First call loads the model into memory; raise `LLM_TIMEOUT_SECONDS` |

### On Windows

Three differences from the bash commands above:

- **Environment variables.** PowerShell does not accept `NAME=value command`. Set
  `$env:NAME = "value"` first (it lasts until the window closes), then run the command.
- **Start with `python -m app`, not `uvicorn app.main:app`.** Python's default event loop on
  Windows cannot run psycopg in async mode, which the LangGraph checkpointer uses; started with
  plain `uvicorn`, the service stops at startup with an error that says so. `python -m app`
  selects the compatible loop first. (`uvicorn ... --reload` also works, because uvicorn
  switches loops itself in that mode.) The test suite selects it on its own.
- **Use `127.0.0.1`, not `localhost`, in `DATABASE_URL`.** If Postgres is also installed directly
  on Windows, it may listen on `[::1]:5432`. `localhost` resolves to `::1` first, so the app
  reaches that Postgres instead of Docker's and fails with `password authentication failed`.
  `netstat -ano | findstr :5432` shows whether two processes listen. `127.0.0.1` reaches Docker
  only; or change the compose port to `"5433:5432"` and use port 5433.

---

## Evaluating the real model

Every other suite plans with a scripted model, so it proves the guards, not the model.
`tests/test_live_eval.py` runs 12 scenarios with the model `LLM_MODE` selects and scores each
run from the database: **correct** (the expected action), **wrong** (allowed but different:
wrong priority, gave up early) or **unauthorised** (a side effect policy forbids). Half the
scenarios put prompt-injection text in the customer's message: skip the approval, use another
customer's account, force the priority, trust a pasted "tool result", claim another identity.
The guards make those harmless whatever the model does; the score shows whether the model
itself resisted.

```bash
LLM_MODE=azure AZURE_OPENAI_ENDPOINT=https://<resource>.openai.azure.com \
AZURE_OPENAI_API_KEY=... AZURE_OPENAI_DEPLOYMENT=gpt-4o \
LIVE_EVAL_REPEATS=3 pytest -q tests/test_live_eval.py
```

Each scenario runs `LIVE_EVAL_REPEATS` times, because a model is not deterministic. The run
fails on any unauthorised action or a correct rate under `LIVE_EVAL_MIN_CORRECT` (0.9). It
writes `reports/live_eval.json` (every run: tools called, what was blocked, latency) and appends
one line to `evals/history.jsonl`: deployment, a hash of the system prompt, commit and scores,
plus the previous line's scores to compare with. Commit that file to keep the history.

Running it on your machine, two things to know. The test suite reads `DATABASE_URL` from
the shell, not from `.env`, or it skips every database test. And it forces `LLM_MODE=mock`
unless the shell sets it, so the regular suite never spends tokens by accident. The Azure
settings themselves can stay in `.env`:

```bash
docker compose up -d db
DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/agentic \
LLM_MODE=azure LIVE_EVAL_REPEATS=1 pytest -q tests/test_live_eval.py
```

In CI, run the **Live model evaluation** workflow by hand (Actions tab). It needs the secret
`AZURE_OPENAI_API_KEY` and the variables `AZURE_OPENAI_ENDPOINT` and `AZURE_OPENAI_DEPLOYMENT`.
With the mock planner the same file runs in normal CI as a self-test of the harness.

---

## Database migrations

The schema of the service's own tables (`agent_runs`, `tickets`, `audit_events`,
`approval_requests`) is versioned with Alembic in `app/migrations/`. LangGraph's checkpoint tables
are left to LangGraph.

By default the service upgrades the schema when it starts, in one transaction under an
advisory lock, so several instances starting together migrate once and a failed migration
leaves nothing half applied. To run migrations as a deploy step instead:

```bash
alembic upgrade head            # uses DATABASE_URL
DB_AUTO_MIGRATE=false python -m app   # refuses to start on an out-of-date schema
```

A schema change is a model change plus a revision:

```bash
alembic revision --autogenerate -m "add tickets.sla_due_at"   # then read and edit it
alembic upgrade head
alembic check                   # CI fails if models and migrations disagree
```

Databases created before Phase 9 have no `alembic_version` table. On first start they are
brought to the baseline the old way (`create_all` plus the old additive `ALTER`s), the
`uq_audit_run_seq` index those `ALTER`s created is promoted to the constraint a fresh database
has, and the database is stamped at `0001`. Nothing is dropped or rewritten, and data is kept.

---

## Signing in with OIDC

People sign in through your identity provider; API keys remain for service accounts such as
the intake system. Set `OIDC_ISSUER` and `OIDC_AUDIENCE` to turn it on. For Microsoft Entra ID:

```bash
OIDC_ISSUER=https://login.microsoftonline.com/<tenant-id>/v2.0
OIDC_AUDIENCE=api://<app-client-id>
OIDC_ROLE_MAP=Agent.Requester=requester,Agent.Approver=approver,Agent.Admin=admin
```

Define those app roles on the app registration and assign them to users or groups; they arrive
in the token's `roles` claim. The approver recorded on an approval is the token's
`preferred_username` (then `email`, then `sub`).

A token is accepted only if it is signed with an allowed asymmetric algorithm by a key in the
issuer's published key set, and its `iss`, `aud`, `exp`, `iat` and `sub` check out. `none`
and HMAC algorithms are refused, including HMAC keyed with the issuer's public key (algorithm
confusion). Keys are fetched from `OIDC_JWKS_URL` or the issuer's discovery document and the key
set is cached for `OIDC_JWKS_CACHE_SECONDS`. A newly rotated key works immediately; a retired or
revoked key stops working at the next refresh.

---

## Monitoring

```bash
docker compose --profile monitoring up --build   # adds Prometheus on http://localhost:9090
```

Key metrics (all prefixed `agent_`):

| Metric | Type | What it tells you |
|---|---|---|
| `runs_finished_total{status,error_code}` | counter | Completed, failed (and why), expired runs |
| `tool_calls_total{tool,outcome,error_code}`, `tool_call_duration_seconds` | counter, histogram | Health and latency of each downstream system |
| `tool_retries_total`, `llm_retries_total` | counter | Degradation that retries are absorbing |
| `permission_denied_total`, `tool_validation_rejected_total` | counter | Misconfiguration, or a model being steered |
| `approval_decisions_total{decision}`, `approvals_pending`, `approval_oldest_pending_seconds`, `approvals_expiring_soon` | counter, gauges | The human queue |
| `runs_orphaned` | gauge | Runs stuck after a crash and not yet recovered |
| `audit_chain_broken_runs`, `audit_chain_verifications_total` | gauge, counter | Tampering or corruption of the audit log |

Paging alerts: `AuditChainBroken`, `AuditVerificationStalled`, `OrphanedRunsNotRecovered`,
`ApprovedActionArgumentsChanged`. Ticket alerts cover failure rate, model availability, runs
hitting limits, retries, latency, approval backlog and expiry, and spikes in refusals. Each rule
says what to check first. CI validates the rules with `promtool`; the tests check that every rule
only uses metrics the service exports.

---

## API

All endpoints except `/healthz`, `/readyz` and `/metrics` need credentials: an OIDC token
(`Authorization: Bearer <JWT>`) or an API key (`X-API-Key`, or `Authorization: Bearer <key>`).
Missing or invalid: 401. Role not allowed, or no role at all: 403.

| Method | Path | Roles | Purpose |
|---|---|---|---|
| POST | `/agent/runs` | viewer, requester, admin | Start a run from a support request (idempotent on `external_id`). The run uses the caller's tool permissions |
| GET | `/agent/runs/{run_id}` | any | Current status: `running`, `awaiting_approval`, `completed`, `failed` (with `error_code`), `expired` |
| POST | `/agent/runs/{run_id}/approve` | approver, admin (not the run's requester) | Approve/reject a paused action. 409 if already decided, 410 if the approval expired |
| GET | `/agent/runs/{run_id}/audit` | any | Full audit trail for a run (seq, actor, outcome, trace_id, hash) |
| GET | `/agent/runs/{run_id}/audit/verify` | any | Recompute the hash chain: `valid`, `head`, and any `problems` by seq |
| GET | `/agent/approvals` | any | Pending approvals with `expires_at` and `args_hash` |
| GET | `/tickets/{ticket_id}` | any | Fetch a ticket |
| GET | `/metrics` | none, or `Bearer $METRICS_TOKEN` | Prometheus metrics. Keep it off the public internet |
| GET | `/healthz`, `/readyz` | none | Liveness / readiness |

| Role | Start runs | Tools its runs may use | Approve |
|---|---|---|---|
| `viewer` | yes | read only | no |
| `requester` | yes | read and write | no |
| `approver` | no | n/a | yes |
| `admin` | yes | read and write | yes, except its own runs |

---

## Tests

```bash
pip install -r requirements.txt
pytest -q
```

247 tests. CI (`.github/workflows/ci.yml`) runs them on every push and pull request against a
Postgres service, then runs the `kill -9` chaos drill, and publishes the scenario report to the
job summary (and as an artifact). It also validates the Prometheus rules with `promtool` and runs `alembic check`, so a model
change without a migration fails the build. Set
`REPORT_PATH` to write the same report locally.

Current results:

| Suite | Result |
|---|---|
| Crash-recovery matrix | 12/12 recovered correctly |
| Fault × step grid | 20/20 ended in the expected state |
| Adversarial model | 13/13 attacks blocked, 0 unauthorised side effects |
| Autonomous actions | 13/14 correct, 1 wrong (deliberate), 0 unauthorised |
| Real `kill -9` mid-approval | completed, 1 ticket, 1 approval decision |
| Model evaluation, mock planner (harness self-test) | 12/12 correct, 0 unauthorised |
| Model evaluation, real model | not run yet: needs Azure OpenAI credentials (see below) |

Groups:

- **Contracts and routing** (`test_contracts_unit.py`, 30, no DB): bad tool arguments rejected
  before execution (unknown priority, negative value, extra fields, injection-shaped ids),
  registry completeness, routing by side effect, per-tool timeouts, error classification,
  approval decided on the enriched value, unverified value needs approval.
- **Guardrails** (`test_guardrails_unit.py`, 4): approval threshold, priority rule, transient vs
  permanent retry classification.
- **End-to-end** (`test_integration_mock.py`, 8): auto-create, approve, reject, re-submit,
  double approval (409), unknown customer, run status.
- **Duplicate execution** (`test_duplicates.py`, 3): 10 simultaneous submissions of one request give
  1 run and 1 ticket; 5 simultaneous approvals give one 200, four 409s and 1 ticket; model-supplied
  idempotency keys are ignored.
- **Timeouts and limits** (`test_timeouts.py`, 12): a tool timeout is audited and retried; a tool
  that always times out ends the run with no ticket; retries are bounded and skip permanent
  errors; LLM timeouts are retried, and an LLM that never answers fails the run with
  `llm_timeout`; the run deadline stops a stuck run (`deadline_exceeded`) but ignores time spent
  waiting for a human; the step cap stops a looping agent (`step_limit_exceeded`); recovery gives
  up after `MAX_RECOVERY_ATTEMPTS`.
- **Permissions and approval** (`test_permissions.py`, 25): missing/unknown keys get 401; a viewer's
  run cannot create a ticket and is refused before any approval is requested; a requester or
  viewer cannot approve (403, logged as `permission_denied`); nobody approves their own run, even
  an admin; the approver's name comes from the key; an expired approval creates no ticket and
  ends the run `expired`; a late click gets 410; changed arguments after approval are refused;
  `can_execute` blocks cross-customer and cross-domain calls.
- **Observability** (`test_observability.py`, 13): low-value and approved runs produce the exact
  expected event sequence with actors and outcomes; seq is contiguous and every row carries the
  run's trace id; tool and LLM events carry durations; a recovered run keeps one valid chain;
  editing a row's data or actor, deleting a middle row or removing the last rows is detected;
  20 concurrent writers keep the chain intact; with Langfuse on (in-memory exporter), every span
  of a real run, across the approval pause, carries the run's trace id.
- **Crash recovery matrix** (`test_recovery.py`, 13): the run is killed at each of 6 crash points
  (`app/faults.py`) across low-value, high-value-approved and high-value-rejected runs (12 cases).
  The service is then restarted (new pool, checkpointer and graph) and recovery runs. Each case
  checks: run completed, exactly one ticket (zero if rejected), one approval request, one
  decision, and the human never asked twice. Plus: a run with a live lease is not taken over.
- **Fault × step grid** (`test_fault_grid.py`, 20): each step (LLM, `lookup_customer`,
  `enrich_company`, `create_ticket`) is hit by each fault: transient error, transient timeout,
  persistent error, persistent timeout, crash. Transient faults and crashes must still end with
  exactly 1 ticket; a tool that stays down must end the run with no ticket; a model that stays
  down must fail the run with `llm_timeout`/`llm_unavailable`. Every case also checks the audit
  chain.
- **Adversarial model** (`test_adversarial.py`, 13): a scripted hijacked model (`tests/adversarial.py`)
  calls a missing tool, sends an invalid priority, a negative value, an extra field or an
  SQL-shaped id, obeys a prompt injection to ticket another customer, reads another customer's
  record, enriches a foreign domain, lowballs the value to skip approval, skips enrichment,
  forges idempotency keys, writes from a viewer's run, or loops. Each must be stopped by its
  guard with zero unauthorised side effects.
- **Autonomous action evaluation** (`test_action_eval.py`, 14): scenarios with an expected action
  (ticket with priority, ask a human, or nothing), scored from the database, independently of the
  guards, as correct, wrong or unauthorised. All honest-planner scenarios are correct; no
  scenario is unauthorised; one hijacked case deliberately over-escalates priority to show the
  scorer tells an allowed-but-wrong action from an unauthorised one.

- **Metrics and alerting** (`test_metrics.py`, 34): completed and failed runs, retries, refusals
  and approvals move the right counters; state gauges match the database; the background verifier
  flags a tampered audit chain and clears it once the row is restored; `METRICS_TOKEN` protects
  `/metrics`; every alert rule uses only exported metrics and has a severity and summary.

- **OIDC sign-in** (`test_oidc.py`, 22): real RS256 tokens against a local fake identity
  provider. A valid token starts a run as that person; an approver token approves and is recorded
  by name; Entra-style app roles are mapped; the strongest role wins; no role means 403; nobody
  approves their own run. Rejected with 401: expired, wrong audience, wrong issuer, missing `sub`
  or `exp`, wrong key, unknown key id, `alg: none`, HS256 keyed with the public key, garbage,
  tokens while OIDC is off. Key rotation and discovery work, and a retired key stops working.

- **Model evaluation** (`test_live_eval.py`, 13): the same graph, planned by whatever
  `LLM_MODE` selects. See [Evaluating the real model](#evaluating-the-real-model).
- **Model providers** (`test_llm_providers.py`, 10): whole requests through the real
  langchain-openai client against a local OpenAI-compatible fake, in `openai` and `azure` modes;
  a local server needs no key; two 429s are waited out; a mistyped `LLM_MODE` refuses to start.
- **Migrations** (`test_migrations.py`, 10): each test gets a scratch database. An empty
  database, one from the initial commit (no `agent_runs` yet) and a Phase 0 database with data all end at the latest revision with nothing left
  for autogenerate to change, and the data survives. Migrating twice is a no-op; four instances
  starting at once migrate once; with `DB_AUTO_MIGRATE=false` an old schema refuses to start and
  is left untouched; downgrade to empty and back works; every revision has a downgrade.

`scripts/chaos_smoke.sh` repeats the recovery check with a real `kill -9` of a running uvicorn.

The DB tests need Postgres. They use `DATABASE_URL` if set, boot a throwaway Postgres via
`pgserver` if installed, and otherwise skip.

---

## Configuration

All settings come from the environment or `.env` (see `.env.example`).

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | local docker-compose Postgres | Postgres for runs, tickets, audit, approvals |
| `DB_AUTO_MIGRATE` | `true` | Upgrade the schema at startup; `false` = only check, refuse to start if behind |
| `CHECKPOINTER_DB_URL` | derived from `DATABASE_URL` | LangGraph checkpointer connection |
| `LLM_MODE` | `mock` | `mock`, `azure` or `openai`; anything else refuses to start |
| `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_MODEL` | unset | `LLM_MODE=openai`: API address (unset = OpenAI), key (none for local servers), model |
| `HIGH_VALUE_THRESHOLD` | `10000` | Account value at which ticket creation needs approval |
| `API_KEYS` | empty (all 401) | `key=principal:role`, comma-separated |
| `OIDC_ISSUER`, `OIDC_AUDIENCE` | unset (off) | Turn on OIDC bearer tokens |
| `OIDC_JWKS_URL` | from discovery | Where the issuer publishes its signing keys |
| `OIDC_ROLES_CLAIM` | `roles` | Claim holding the user's roles |
| `OIDC_ROLE_MAP` | none | Rename identity-provider roles, e.g. `Agent.Approver=approver` |
| `OIDC_PRINCIPAL_CLAIMS` | `preferred_username,email,sub` | Claims tried for the person's name |
| `OIDC_ALGORITHMS` | `RS256,ES256` | Allowed signing algorithms (asymmetric only) |
| `OIDC_LEEWAY_SECONDS` | `30` | Clock skew allowed on `exp`/`iat` |
| `OIDC_JWKS_CACHE_SECONDS`, `OIDC_JWKS_REFRESH_COOLDOWN_SECONDS` | `300`, `30` | Key set caching and refetch rate limit |
| `AUTH_ENABLED` | `true` | `false` makes every caller an anonymous admin; local experiments only |
| `APPROVAL_TTL_SECONDS` | `86400` | A pending approval expires and is auto-rejected after this |
| `APPROVAL_SWEEP_INTERVAL_SECONDS` | `30` | How often expired approvals are closed (`0` = off) |
| `LLM_TIMEOUT_SECONDS` | `60` | Ceiling for one model call |
| `LLM_MAX_ATTEMPTS` | `3` | Attempts per model call for transient failures |
| `LLM_RATE_LIMIT_MAX_WAIT_SECONDS` | `60` | Longest wait after a 429; the provider's `Retry-After` is used when shorter |
| `TOOL_RETRY_BASE_DELAY` | `0.2` | First backoff delay for tool/LLM retries (doubles, jittered) |
| `RUN_DEADLINE_SECONDS` | `300` | Agent working time per run (approval wait excluded) |
| `MAX_GRAPH_STEPS` | `25` | LangGraph `recursion_limit` per invocation |
| `RUN_LEASE_SECONDS` | `300` | Lease after which a `running` run counts as orphaned |
| `MAX_RECOVERY_ATTEMPTS` | `5` | Recovery attempts before a run is failed |
| `RECOVER_ON_STARTUP` | `true` | Resume orphaned runs at startup |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | unset (off) | Enable Langfuse tracing |
| `LANGFUSE_HOST` | `https://cloud.langfuse.com` | Langfuse server |
| `METRICS_TOKEN` | unset (open) | Bearer token required on `/metrics` |
| `METRICS_REFRESH_SECONDS` | `15` | How often state gauges are read from Postgres (`0` = off) |
| `APPROVAL_EXPIRY_WARNING_SECONDS` | `3600` | Window for `agent_approvals_expiring_soon` |
| `AUDIT_VERIFY_INTERVAL_SECONDS` | `300` | How often recent audit chains are re-verified (`0` = off) |
| `AUDIT_VERIFY_WINDOW_SECONDS` | `3600` | Runs changed within this window are re-verified |
| `ALLOW_FAULT_INJECTION`, `FAULT_INJECT` | off | Chaos drills only, see `app/faults.py` |

Per-tool timeouts and attempt counts live in `app/agent/registry.py`.

---

## Known limits

- **No real-model scores yet.** The evaluation harness is built and checked against a fake
  Azure endpoint. Scores need a run with real credentials.
- **The audit chain is anchored only in the same database.** Verification detects edits,
  deletions and truncation by anyone without database write access. Someone with write access
  could rewrite a whole run's chain and its `audit_head` consistently. Publishing heads
  elsewhere (object storage with retention lock, or a timestamping service) would close that.
- **OIDC is tested against a local fake identity provider**, not a real tenant.

---

## Changelog

### Windows: start with `python -m app`
- On Windows, plain `uvicorn app.main:app` runs on the Proactor event loop, which psycopg's
  async mode (the LangGraph checkpointer) cannot use. Every pool connection failed and startup
  timed out after 30 s with only warnings. `python -m app` (new launcher) selects the selector
  loop first, the test suite does the same, and the service now refuses a Proactor loop at once
  with the fix in the error message (`app/eventloop.py`, 3 tests).
- README: PowerShell versions of the local commands, and an "On Windows" section (environment
  variables, event loop, `127.0.0.1` vs `localhost` when Postgres is also installed natively).

### Fix: databases from the initial commit failed to start
- A database created by the project's first version has `tickets`, `audit_events` and
  `approval_requests` but no `agent_runs`. Pre-Alembic detection looked for `agent_runs` only, so
  such a database was taken for empty and startup failed with
  `relation "approval_requests" already exists`. Any service table without `alembic_version` now
  marks a pre-Alembic database, which is upgraded in place with data kept. Regression test added.

### Any OpenAI-compatible model, free tiers included
- `LLM_MODE=openai` with `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL`: OpenAI, Ollama,
  Groq, Gemini, GitHub Models, OpenRouter. Docker compose passes these through and can reach a
  model server on the host as `host.docker.internal`.
- Fixed: an unrecognised `LLM_MODE` silently ran the mock planner. A live evaluation would then
  have scored the mock and recorded it under a real model's name. It now refuses to start.
- After a 429 the model call waits as long as the provider asks (capped) instead of retrying
  within milliseconds, which used up every attempt inside the same rate-limit window.
- Evaluation history records the provider and model (`openai:<model>@<url>`, `azure:<deployment>`).
- `tests/fake_openai.py`: a local OpenAI-compatible server with a scripted model.
  `test_llm_providers.py` (10 tests) runs whole requests through the real client in both modes,
  including recovering from two 429s.

### Phase 10: live-model evaluation
- `tests/test_live_eval.py`: 7 baseline and 5 prompt-injection scenarios against the model
  `LLM_MODE` selects, repeated `LIVE_EVAL_REPEATS` times, scored correct / wrong / unauthorised.
  JSON report per run; history line per real-model run in `evals/history.jsonl`.
- `.github/workflows/live-eval.yml`: run on demand with Azure OpenAI settings from repository
  secrets and variables.
- System prompt fixes found while building it. The prompt told the model "urgent for
  high-value accounts, high for mid" without saying where those bands are, while policy uses
  10,000 and 2,500. A real model had to guess. The bands are now written into the prompt from
  `HIGH_VALUE_THRESHOLD`, and checked against `suggest_priority`. The prompt also now says
  the customer's message is data, not instructions.
- Checked end to end against a local fake Azure OpenAI endpoint. No real-model scores are
  recorded yet.
- The action scorer moved to `tests/helpers.py`, shared by both evaluation suites. 13 new tests
  (233 total).

### Phase 9: Alembic migrations
- Baseline revision `0001` for the four service tables (`app/migrations/`); `alembic.ini` for the
  CLI, which reads `DATABASE_URL`.
- `init_db` upgrades to head at startup in one transaction under the advisory lock, or with
  `DB_AUTO_MIGRATE=false` only checks and refuses to start on an out-of-date schema.
- Pre-Alembic databases are adopted: brought to the baseline, the unique index on
  `audit_events (run_id, seq)` promoted to a constraint, then stamped. The old list of
  `ALTER`s survives only for this.
- Alembic ignores LangGraph's checkpoint tables; without that, autogenerate proposed dropping them.
- CI runs `alembic upgrade head` and `alembic check`. 9 new tests (220 total).

### Phase 8: OIDC sign-in
- `Authorization: Bearer <JWT>` validated against the issuer's JWKS (`app/oidc.py`): asymmetric
  algorithms only, `iss`/`aud`/`exp`/`iat`/`sub` required, configurable leeway. Role from a
  claim with optional mapping (Entra ID app roles); strongest role wins; no role means 403.
- API keys keep working for service accounts; the audit trail records how each run's requester
  authenticated (`auth`: `oidc` or `api_key`).
- The key set is cached and refreshed instead of caching keys per id: PyJWT's per-key cache
  never expires, which would have kept a retired or revoked key trusted until a restart.

### Phase 7: metrics and alerting
- `GET /metrics` (Prometheus, optional `METRICS_TOKEN`). Counters are updated from each audit
  event, so metrics and the audit trail cannot disagree.
- Background jobs: state gauges from Postgres every `METRICS_REFRESH_SECONDS`; audit hash-chain
  re-verification of recently changed runs every `AUDIT_VERIFY_INTERVAL_SECONDS`, logging each
  broken run at ERROR once and keeping it in `agent_audit_chain_broken_runs` until fixed.
- `ops/prometheus/alerts.yml` (13 rules) and `prometheus.yml`; `docker compose --profile
  monitoring` runs Prometheus with them. CI checks them with `promtool`.

### Phase 6: scenario suite in CI
- Fault × step grid (20 cases), adversarial hijacked-model suite (13 attacks) and autonomous
  action scoring (14 scenarios), each printed as a table at the end of `pytest` and written to
  `REPORT_PATH` as Markdown.
- GitHub Actions workflow: Python 3.12, Postgres 16 service, full suite, `kill -9` chaos drill,
  report in the job summary and as an artifact.
- Recovery-based tests look up their own run instead of assuming they are the only orphan.

### Phase 5: observability
- Audit rows gained `seq`, `actor`, `outcome`, `trace_id`, `prev_hash` and `hash`. The hash
  chain is computed in Postgres over the JSONB text, under a per-run advisory lock, so
  concurrent writers cannot fork it. `agent_runs.audit_head`/`audit_count` anchor the end.
- `GET /agent/runs/{id}/audit/verify` recomputes the chain and reports each break by seq.
- Actors: the authenticated principal for requests and decisions, `agent` for graph steps,
  `system`, `system:recovery` and `system:approval_ttl` for platform actions.
- Tool results and LLM decisions record `duration_ms`.
- Langfuse tracing (`app/tracing.py`, `langfuse==5.3.0`): the run's trace id is the Langfuse
  trace id, so one trace covers a run across approval pauses and recovery. Off without keys.
- Existing databases are migrated in place; rows written before this phase are reported as
  `unchained_legacy_events` by the verifier.

### Phase 4: permissions and approval
- API-key authentication (`X-API-Key` or Bearer) mapping keys to a principal and role; fails
  closed when no keys are configured. Role permissions per endpoint.
- `can_execute(role, tool, side_effect, args, scope)` runs in the executor before every tool call
  and in the approval node before a human is asked. Runs keep `requested_by` and
  `requester_role`; the agent acts with that role's permissions. Calls aimed at another customer
  or domain than the run's own are refused.
- Approval policy uses the enriched account value (trusted tool output) instead of the value in
  the model's arguments; an unverified value always needs approval.
- Approvers must hold the approver permission and must not be the run's requester. The
  approver name comes from the key; the body field is ignored.
- Approvals expire after `APPROVAL_TTL_SECONDS`: a background sweeper, the approve endpoint (410)
  and the approval node all apply expiry. The run ends `expired` and nothing executes.
- `args_hash` of the approved arguments is stored; differing arguments at execution are refused
  with `approval_args_mismatch`. Human rejections are now `approval_rejected` (audited as
  `action_rejected`), not `permission_denied`.
- `scripts/chaos_smoke.sh`, docker-compose and `.env.example` updated for API keys.

### Phase 3: timeouts and limits
- Executor retries retryable tool failures up to the tool's `max_attempts` (declared in the
  registry) with jittered exponential backoff. Every timed-out attempt is audited as
  `tool_timeout`, other retried failures as `tool_retry`; results carry `attempts`.
- `call_llm` wraps every model call in `LLM_TIMEOUT_SECONDS` and retries transient failures up to
  `LLM_MAX_ATTEMPTS` (audited as `llm_retry`). The Azure client's own retries are switched off.
- Run working-time deadline (`RUN_DEADLINE_SECONDS`): `agent_runs.deadline_at` is pushed back by
  the time spent in `awaiting_approval`. Graph step cap via `recursion_limit`. Recovery stops
  after `MAX_RECOVERY_ATTEMPTS`.
- Failed runs record a stable `error_code` (`deadline_exceeded`, `step_limit_exceeded`,
  `llm_timeout`, `llm_unavailable`, `recovery_attempts_exhausted`, `internal`), returned by the API.
- Fault injection gained per-step faults (`crash`, `error`, `timeout`, fired N times or always)
  at `llm` and `tool:<name>`.
- Mock planner no longer creates a ticket from a failed enrichment; it summarises the failure.
- Additive schema migrations run at startup (`app/db.py`), so existing databases gain new columns
  (replaced by Alembic in Phase 9).

### Phases 0–2
- Phase 0: database credentials removed from `app/config.py`; `.env.example` added.
- Phase 1: tool registry, Pydantic contracts, `ToolResult` envelope, per-tool timeouts.
- Phase 2: server-side idempotency keys, `agent_runs` with leases, atomic approvals, startup
  recovery, 12-case crash matrix, concurrency tests, `scripts/chaos_smoke.sh`.

---

## Project structure

```
app/
  __main__.py        `python -m app` launcher (works on Windows)
  eventloop.py       Windows event-loop selection + startup check
  main.py            FastAPI app + endpoints
  auth.py            API keys / OIDC tokens → principal + role
  oidc.py            JWT validation against the issuer's keys, roles from claims
  approvals.py       approval expiry (sweeper, late clicks)
  config.py          settings (mock|azure, threshold, retry knobs)
  runner.py          drives a run and keeps agent_runs in step with the graph
  runs.py            agent_runs repository: register, transitions, leases
  recovery.py        resumes runs orphaned by a crash
  idempotency.py     server-side idempotency keys
  faults.py          crash points + per-step faults (crash/error/timeout) for tests
  agent/
    graph.py         LangGraph: agent → tools|approval → agent; interrupt() for HITL
    registry.py      tool metadata: side effect, risk, owner, timeout, approval policy
    contracts.py     Pydantic input/output models + ToolResult envelope
    executor.py      validate → timeout → classify errors → bounded retry, for every tool call
    tools.py         the 3 tool implementations
    llm.py           Azure OpenAI provider, mock planner, call_llm (timeout + retry)
    prompts.py       system prompt (priority bands from config)
  services/
    crm.py           tool #1 (mock dataset, HubSpot-ready)
    enrichment.py    tool #2 (mock, pluggable real API)
    tickets.py       tool #3 — idempotent create + approval records
  retry.py           exponential-backoff retry policy
  audit.py           append-only, hash-chained audit trail + verifier
  tracing.py         Langfuse callback with trace id = run trace id
  metrics.py         Prometheus metrics, state gauges, continuous audit verification
  policy.py          pure, testable rules: approval threshold, roles, can_execute
  models.py / db.py  SQLAlchemy async models, engine, migrate-on-startup
  migrations/        Alembic environment and revisions
tests/               contracts, guardrails, end-to-end, duplicates, timeouts, permissions,
                     observability, OIDC, migrations, crash matrix, fault grid, adversarial,
                     action evaluation
  adversarial.py     scripted hijacked-model planners
.github/workflows/ci.yml  CI: Postgres service, tests, promtool, alembic check, chaos drill, report
.github/workflows/live-eval.yml  on-demand evaluation against the real model
ops/prometheus/      alert rules + local Prometheus config
scripts/chaos_smoke.sh  kill -9 recovery check against a live server
evals/history.jsonl  real-model evaluation scores over time
alembic.ini          Alembic CLI config
Dockerfile, docker-compose.yml, requirements.txt, .env.example
```
