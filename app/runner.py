"""Drives a run through the graph and keeps agent_runs in step with it.

Used by the API (start, approve) and by crash recovery, so all three paths
share one definition of "what happens after the graph returns".
"""
from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, HumanMessage

from . import audit, runs
from .agent.graph import tool_results
from .context import set_run_id
from .faults import SimulatedCrash, maybe_crash
from .logging_config import get_logger
from .schemas import RunResponse
from .services import tickets

logger = get_logger(__name__)


def config_for(run_id: str) -> dict:
    return {"configurable": {"thread_id": run_id}}


def initial_state(request: dict[str, Any]) -> dict[str, Any]:
    return {
        "messages": [HumanMessage(content=_dump(request))],
        "external_id": request["external_id"],
    }


def _dump(request: dict[str, Any]) -> str:
    import json

    return json.dumps(request, sort_keys=True)


def _pending_interrupt(state) -> dict | None:
    for task in state.tasks:
        interrupts = getattr(task, "interrupts", None)
        if interrupts:
            return getattr(interrupts[0], "value", None)
    return None


async def recorded_decision(run_id: str, interrupt_payload: dict | None) -> dict | None:
    """The stored human decision for the action a run is paused on, if any."""
    if not interrupt_payload or not interrupt_payload.get("action_id"):
        return None
    return tickets.decision_from_record(
        await tickets.get_approval(run_id=run_id, tool_call_id=interrupt_payload["action_id"])
    )


async def drive(graph, run_id: str, graph_input: Any) -> RunResponse:
    """Advance the run, then record the resulting status.

    A `SimulatedCrash` propagates untouched: the process "died", so nothing
    after it may run — that is what recovery is tested against.
    """
    set_run_id(run_id)
    config = config_for(run_id)
    await runs.renew_lease(run_id)
    try:
        await graph.ainvoke(graph_input, config)
    except SimulatedCrash:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("run failed")
        await runs.transition(run_id, runs.FAILED, error=f"{type(exc).__name__}: {exc}")
        await audit.record("run_failed", data={"error": f"{type(exc).__name__}: {exc}"})
        return RunResponse(run_id=run_id, status=runs.FAILED, error=str(exc))
    return await settle(graph, run_id)


async def settle(graph, run_id: str) -> RunResponse:
    """Translate checkpoint state into a run status (idempotent)."""
    set_run_id(run_id)
    state = await graph.aget_state(config_for(run_id))
    if state.next:
        payload = _pending_interrupt(state)
        if payload is not None:
            if await runs.transition(run_id, runs.AWAITING_APPROVAL, from_statuses=(runs.RUNNING,)):
                await audit.record("run_paused", data={"action_id": payload.get("action_id")})
            return RunResponse(run_id=run_id, status=runs.AWAITING_APPROVAL, approval=payload)
        # Mid-run with no interrupt: still in flight (or orphaned, for recovery).
        return RunResponse(run_id=run_id, status=runs.RUNNING)

    maybe_crash("before_final_status")
    if await runs.transition(run_id, runs.COMPLETED, from_statuses=(runs.RUNNING,)):
        await audit.record("run_completed")
    return await describe(graph, run_id)


async def describe(graph, run_id: str) -> RunResponse:
    """Read-only view of a run, safe to call any number of times."""
    run = await runs.get(run_id)
    if run is None:
        return RunResponse(run_id=run_id, status="not_found")
    status = run["status"]
    state = await graph.aget_state(config_for(run_id))
    messages = (state.values or {}).get("messages", []) if state else []

    if status == runs.AWAITING_APPROVAL:
        return RunResponse(run_id=run_id, status=status, approval=_pending_interrupt(state))
    if status in (runs.RUNNING, runs.FAILED):
        return RunResponse(run_id=run_id, status=status, error=run.get("last_error"))

    summary = None
    for message in reversed(messages):
        if isinstance(message, AIMessage) and not getattr(message, "tool_calls", None):
            summary = message.content
            break

    # Tickets this run acted on, from the create_ticket results. Correct for
    # duplicates too: the result references the pre-existing ticket.
    out: list[dict] = []
    seen: set[str] = set()
    for envelope in tool_results(messages, "create_ticket"):
        ticket_id = (envelope.get("data") or {}).get("ticket_id")
        if ticket_id and ticket_id not in seen:
            seen.add(ticket_id)
            ticket = await tickets.get_ticket(ticket_id)
            if ticket:
                out.append(ticket)
    return RunResponse(run_id=run_id, status=status, summary=summary, tickets=out)
