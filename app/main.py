"""FastAPI surface for the Agentic Integration Service.

Every endpoint except /healthz and /readyz needs an API key (X-API-Key) that
maps to a principal and a role; see app/auth.py and app/policy.py.

Endpoints:
  POST /agent/runs                  - start a run (idempotent on external_id)
  GET  /agent/runs/{run_id}         - current status of a run
  POST /agent/runs/{run_id}/approve - resolve a human-in-the-loop approval
  GET  /agent/runs/{run_id}/audit   - full audit trail for a run
  GET  /agent/runs/{run_id}/audit/verify - check the audit hash chain
  GET  /agent/approvals             - list pending approvals (the human queue)
  GET  /tickets/{ticket_id}         - fetch a ticket
  GET  /metrics                      - Prometheus metrics (optional bearer token)
  GET  /healthz, /readyz            - liveness / readiness
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import text

from . import approvals, audit, faults, metrics, recovery, runner, runs, tracing
from .auth import Principal, current_principal, require
from .agent.graph import build_graph
from .config import settings
from .context import set_run_id
from .db import async_session, init_db
from .eventloop import check_running_loop
from .logging_config import configure_logging, get_logger
from .policy import may_approve
from .schemas import ApprovalDecision, RunRequest, RunResponse
from .services import tickets

logger = get_logger(__name__)


def _graph():
    return app.state.graph


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging()
    if not settings.auth_enabled:
        logger.warning("AUTH_ENABLED=false: every caller is an anonymous admin. Never do this in production.")
    elif not settings.api_keys:
        logger.warning("no API_KEYS configured: every protected endpoint will return 401")
    check_running_loop()  # before anything else: a clear error, not a 30 s pool timeout
    faults.arm_from_settings()
    await init_db()
    async with AsyncConnectionPool(
        conninfo=settings.checkpointer_db_url,
        max_size=5,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        check=AsyncConnectionPool.check_connection,  # pre-ping equivalent
    ) as pool:
        checkpointer = AsyncPostgresSaver(pool)
        await checkpointer.setup()
        _app.state.graph = build_graph(checkpointer)
        background: list[asyncio.Task] = []
        if settings.recover_on_startup:
            # Resume runs a previous process left half-done. Runs in the
            # background so a long backlog does not block readiness.
            background.append(asyncio.create_task(recovery.recover_orphans(_app.state.graph)))
        if settings.approval_sweep_interval_seconds > 0:
            background.append(asyncio.create_task(approvals.sweeper(_app.state.graph)))
        background.extend(asyncio.create_task(job) for job in metrics.background_jobs())
        logger.info("service started")
        try:
            yield
        finally:
            for task in background:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            if tracing.enabled():
                tracing.shutdown()


app = FastAPI(title="Agentic Integration Service", version="1.5.0", lifespan=lifespan)


@app.post("/agent/runs", response_model=RunResponse)
async def create_run(req: RunRequest, principal: Principal = Depends(require("runs:create"))) -> RunResponse:
    request = req.support_request.model_dump()
    run, created = await runs.register(
        request["external_id"], request, requested_by=principal.name, requester_role=principal.role
    )
    run_id = run["run_id"]
    set_run_id(run_id)
    if not created:
        # Same source request seen before: report that run, start nothing new.
        resp = await runner.describe(_graph(), run_id)
        return resp.model_copy(update={"deduplicated": True})

    await audit.record(
        "run_started", data={"support_request": request, "role": principal.role, "auth": principal.method},
        actor=principal.name
    )
    faults.maybe_crash("after_run_registered")
    return await runner.drive(_graph(), run_id, runner.initial_state(run))


@app.get("/agent/runs/{run_id}", response_model=RunResponse, dependencies=[Depends(require("runs:read"))])
async def get_run(run_id: str) -> RunResponse:
    if await runs.get(run_id) is None:
        raise HTTPException(status_code=404, detail="run not found")
    return await runner.describe(_graph(), run_id)


@app.post("/agent/runs/{run_id}/approve", response_model=RunResponse)
async def resolve_approval(
    run_id: str, decision: ApprovalDecision, principal: Principal = Depends(current_principal)
) -> RunResponse:
    run = await runs.get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    set_run_id(run_id)

    # Who may decide: an approver role, and never the person who asked.
    verdict = may_approve(principal.role, principal.name, run.get("requested_by"))
    if not verdict.allowed:
        await audit.record(
            "permission_denied", data={"action": "approve", "role": principal.role, "reason": verdict.reason},
            actor=principal.name,
        )
        raise HTTPException(status_code=403, detail=verdict.reason)

    # Only one decision can move the run out of awaiting_approval. A double
    # click, a retried request or a second approver gets 409, not a re-run.
    if not await runs.claim_for_approval(run_id):
        raise HTTPException(
            status_code=409,
            detail=f"run is '{run['status']}', not awaiting approval",
        )
    state = await _graph().aget_state(runner.config_for(run_id))
    payload = runner._pending_interrupt(state)
    record = await tickets.get_pending_approval_for_run(run_id)
    if record is None and payload and payload.get("action_id"):
        record = await tickets.get_approval(run_id=run_id, tool_call_id=payload["action_id"])

    # Too late: the approval expired. Close the run without executing.
    if record is not None and tickets.is_overdue(record):
        await approvals.expire_and_close(_graph(), run_id, record)
        raise HTTPException(status_code=410, detail=f"approval expired at {record['expires_at']}; nothing was executed")

    # Record the decision durably *before* resuming the graph. If the process
    # dies anywhere after this line, recovery resumes with this decision
    # instead of asking the human again (and possibly getting a different one).
    resume = {"approved": decision.approved, "approver": principal.name, "note": decision.note}
    if record is not None:
        first = await tickets.resolve_approval(
            run_id=run_id,
            tool_call_id=record["tool_call_id"],
            approved=decision.approved,
            approver=principal.name,
            note=decision.note,
        )
        if first:
            await audit.record("approval_resolved", record["tool_name"], resume, actor=principal.name)
    # Paused on interrupt(): resume with the decision. Otherwise (the plan was
    # changed under the approval) just continue; the node reads the record.
    return await runner.drive(_graph(), run_id, Command(resume=resume) if payload else None)


@app.get("/agent/runs/{run_id}/audit", dependencies=[Depends(require("runs:read"))])
async def get_audit(run_id: str) -> dict:
    try:
        uuid.UUID(run_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="run_id must be a UUID")
    return {"run_id": run_id, "events": await audit.list_events(run_id)}


@app.get("/agent/runs/{run_id}/audit/verify", dependencies=[Depends(require("runs:read"))])
async def verify_audit(run_id: str) -> dict:
    """Recompute the run's audit hash chain; `valid` is false if any row was
    edited, removed or reordered."""
    try:
        uuid.UUID(run_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="run_id must be a UUID")
    if await runs.get(run_id) is None:
        raise HTTPException(status_code=404, detail="run not found")
    return await audit.verify_chain(run_id)


@app.get("/agent/approvals", dependencies=[Depends(require("runs:read"))])
async def get_pending_approvals() -> dict:
    return {"pending": await tickets.list_pending_approvals()}


@app.get("/tickets/{ticket_id}", dependencies=[Depends(require("runs:read"))])
async def get_ticket(ticket_id: str) -> dict:
    try:
        uuid.UUID(ticket_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="ticket_id must be a UUID")
    ticket = await tickets.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="ticket not found")
    return ticket


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics(authorization: str | None = Header(default=None)) -> Response:
    """Prometheus scrape endpoint. Keep it off the public internet; set
    METRICS_TOKEN to require a bearer token from the scraper."""
    from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

    if settings.metrics_token:
        supplied = (authorization or "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(supplied.encode(), settings.metrics_token.encode()):
            raise HTTPException(status_code=401, detail="metrics token required")
    return Response(generate_latest(metrics.REGISTRY), media_type=CONTENT_TYPE_LATEST)


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> dict:
    try:
        async with async_session() as session:
            await session.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"db not ready: {exc}")
    try:
        await _graph().aget_state({"configurable": {"thread_id": "readyz-probe"}})
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"checkpointer not ready: {exc}")
    return {"status": "ready"}
