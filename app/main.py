"""FastAPI surface for the Agentic Integration Service.

Endpoints:
  POST /agent/runs                  - start a run (idempotent on external_id)
  GET  /agent/runs/{run_id}         - current status of a run
  POST /agent/runs/{run_id}/approve - resolve a human-in-the-loop approval
  GET  /agent/runs/{run_id}/audit   - full audit trail for a run
  GET  /agent/approvals             - list pending approvals (the human queue)
  GET  /tickets/{ticket_id}         - fetch a ticket
  GET  /healthz, /readyz            - liveness / readiness
"""
from __future__ import annotations

import asyncio
import contextlib
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import text

from . import audit, faults, recovery, runner, runs
from .agent.graph import build_graph
from .config import settings
from .context import set_run_id
from .db import async_session, init_db
from .logging_config import configure_logging, get_logger
from .schemas import ApprovalDecision, RunRequest, RunResponse
from .services import tickets

logger = get_logger(__name__)


def _graph():
    return app.state.graph


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging()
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
        recovery_task = None
        if settings.recover_on_startup:
            # Resume runs a previous process left half-done. Runs in the
            # background so a long backlog does not block readiness.
            recovery_task = asyncio.create_task(recovery.recover_orphans(_app.state.graph))
        logger.info("service started")
        try:
            yield
        finally:
            if recovery_task and not recovery_task.done():
                recovery_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await recovery_task


app = FastAPI(title="Agentic Integration Service", version="1.1.0", lifespan=lifespan)


@app.post("/agent/runs", response_model=RunResponse)
async def create_run(req: RunRequest) -> RunResponse:
    request = req.support_request.model_dump()
    run, created = await runs.register(request["external_id"], request)
    run_id = run["run_id"]
    set_run_id(run_id)
    if not created:
        # Same source request seen before: report that run, start nothing new.
        resp = await runner.describe(_graph(), run_id)
        return resp.model_copy(update={"deduplicated": True})

    await audit.record("run_started", data={"support_request": request})
    faults.maybe_crash("after_run_registered")
    return await runner.drive(_graph(), run_id, runner.initial_state(request))


@app.get("/agent/runs/{run_id}", response_model=RunResponse)
async def get_run(run_id: str) -> RunResponse:
    if await runs.get(run_id) is None:
        raise HTTPException(status_code=404, detail="run not found")
    return await runner.describe(_graph(), run_id)


@app.post("/agent/runs/{run_id}/approve", response_model=RunResponse)
async def resolve_approval(run_id: str, decision: ApprovalDecision) -> RunResponse:
    run = await runs.get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    set_run_id(run_id)
    # Only one decision can move the run out of awaiting_approval. A double
    # click, a retried request or a second approver gets 409, not a re-run.
    if not await runs.claim_for_approval(run_id):
        raise HTTPException(
            status_code=409,
            detail=f"run is '{run['status']}', not awaiting approval",
        )
    # Record the decision durably *before* resuming the graph. If the process
    # dies anywhere after this line, recovery resumes with this decision
    # instead of asking the human again (and possibly getting a different one).
    state = await _graph().aget_state(runner.config_for(run_id))
    payload = runner._pending_interrupt(state) or {}
    if payload.get("action_id"):
        first = await tickets.resolve_approval(
            run_id=run_id,
            tool_call_id=payload["action_id"],
            approved=decision.approved,
            approver=decision.approver,
            note=decision.note,
        )
        if first:
            await audit.record(
                "approval_resolved", payload.get("tool"),
                {"approved": decision.approved, "approver": decision.approver, "note": decision.note},
            )
    return await runner.drive(_graph(), run_id, Command(resume=decision.model_dump()))


@app.get("/agent/runs/{run_id}/audit")
async def get_audit(run_id: str) -> dict:
    try:
        uuid.UUID(run_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="run_id must be a UUID")
    return {"run_id": run_id, "events": await audit.list_events(run_id)}


@app.get("/agent/approvals")
async def get_pending_approvals() -> dict:
    return {"pending": await tickets.list_pending_approvals()}


@app.get("/tickets/{ticket_id}")
async def get_ticket(ticket_id: str) -> dict:
    try:
        uuid.UUID(ticket_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="ticket_id must be a UUID")
    ticket = await tickets.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="ticket not found")
    return ticket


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
