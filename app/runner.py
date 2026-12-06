"""Drives a run through the graph and keeps agent_runs in step with it.

Used by the API (start, approve) and by crash recovery, so all three paths
share one definition of "what happens after the graph returns".
"""
from __future__ import annotations

import asyncio
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.errors import GraphRecursionError

from . import audit, runs
from .agent.graph import tool_results
from . import tracing
from .agent.llm import LLMUnavailable
from .config import settings
from .context import set_run_id
from .faults import SimulatedCrash, maybe_crash
from .logging_config import get_logger
from .schemas import RunResponse
from .services import tickets

logger = get_logger(__name__)


def config_for(run_id: str) -> dict:
    # recursion_limit caps graph steps per invocation: a model that keeps
    # calling tools in a loop is stopped with step_limit_exceeded.
    return {"configurable": {"thread_id": run_id}, "recursion_limit": settings.max_graph_steps}


def initial_state(run: dict[str, Any]) -> dict[str, Any]:
    """Graph input for a new run. Everything except the message is trusted
    platform data the model cannot change: the request id, the customer the
    run is scoped to, and the authenticated caller whose permissions it uses."""
    request = run["request"]
    return {
        "messages": [HumanMessage(content=_dump(request))],
        "external_id": request["external_id"],
        "customer_id": request["customer_id"],
        "actor": {"name": run.get("requested_by") or "", "role": run.get("requester_role")},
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


async def fail(run_id: str, code: str, message: str) -> RunResponse:
    """Mark the run failed with a stable error code (idempotent)."""
    await runs.transition(run_id, runs.FAILED, error=message, error_code=code)
    await audit.record("run_failed", data={"error_code": code, "error": message}, actor="system")
    return RunResponse(run_id=run_id, status=runs.FAILED, error=message, error_code=code)


async def drive(graph, run_id: str, graph_input: Any) -> RunResponse:
    """Advance the run, then record the resulting status.

    Bounded three ways: the run's remaining working time (RUN_DEADLINE_SECONDS),
    the graph step cap (MAX_GRAPH_STEPS), and per-call LLM/tool timeouts inside
    the graph. Each limit fails the run cleanly with its own error code.

    A `SimulatedCrash` propagates untouched: the process "died", so nothing
    after it may run — that is what recovery is tested against.
    """
    set_run_id(run_id)
    config = tracing.run_config(run_id, config_for(run_id))
    await runs.renew_lease(run_id)
    run = await runs.get(run_id)
    left = runs.seconds_left(run) if run else None
    if left is not None and left <= 0:
        return await fail(run_id, "deadline_exceeded", "run deadline passed before work could continue")

    deadline = asyncio.timeout(left)
    try:
        async with deadline:
            await graph.ainvoke(graph_input, config)
    except SimulatedCrash:
        raise
    except TimeoutError as exc:
        if deadline.expired():
            return await fail(
                run_id, "deadline_exceeded", f"run exceeded its {settings.run_deadline_seconds}s working-time deadline"
            )
        return await _unexpected(run_id, exc)
    except GraphRecursionError:
        return await fail(
            run_id, "step_limit_exceeded", f"run exceeded {settings.max_graph_steps} graph steps"
        )
    except LLMUnavailable as exc:
        return await fail(run_id, exc.code, str(exc))
    except Exception as exc:  # noqa: BLE001
        return await _unexpected(run_id, exc)
    return await settle(graph, run_id)


async def _unexpected(run_id: str, exc: Exception) -> RunResponse:
    logger.exception("run failed")
    return await fail(run_id, "internal", f"{type(exc).__name__}: {exc}")


async def settle(graph, run_id: str) -> RunResponse:
    """Translate checkpoint state into a run status (idempotent)."""
    set_run_id(run_id)
    state = await graph.aget_state(config_for(run_id))
    if state.next:
        payload = _pending_interrupt(state)
        if payload is not None:
            if await runs.transition(run_id, runs.AWAITING_APPROVAL, from_statuses=(runs.RUNNING,)):
                await audit.record("run_paused", data={"action_id": payload.get("action_id")}, actor="system")
            return RunResponse(run_id=run_id, status=runs.AWAITING_APPROVAL, approval=payload)
        # Mid-run with no interrupt: still in flight (or orphaned, for recovery).
        return RunResponse(run_id=run_id, status=runs.RUNNING)

    maybe_crash("before_final_status")
    if await tickets.run_has_expired_approval(run_id):
        if await runs.transition(run_id, runs.EXPIRED, from_statuses=(runs.RUNNING,)):
            await audit.record("run_expired", actor="system")
    elif await runs.transition(run_id, runs.COMPLETED, from_statuses=(runs.RUNNING,)):
        await audit.record("run_completed", actor="system")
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
        return RunResponse(
            run_id=run_id, status=status, error=run.get("last_error"), error_code=run.get("error_code")
        )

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
