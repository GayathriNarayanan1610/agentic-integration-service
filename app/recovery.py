"""Resume runs orphaned by a crashed or restarted process.

A run is orphaned when agent_runs says "running" but its lease has expired:
the instance that owned it stopped renewing. For each claimed run we look at
the last checkpoint and pick the right way back in:

  no checkpoint at all        -> crashed before the graph started: start it
                                 again from the stored request
  paused on an interrupt      -> if the human's decision is already recorded
                                 (crash after /approve accepted it), resume
                                 with that decision; otherwise it is really
                                 waiting for a human: mark awaiting_approval
  checkpoint with next steps  -> crashed mid-step: ainvoke(None) re-runs the
                                 interrupted node; idempotency keys make any
                                 repeated side effect a no-op
  checkpoint with no next     -> graph finished but status was never written:
                                 just settle the status
"""
from __future__ import annotations

from typing import Any

from langgraph.types import Command

from . import audit, runner, runs
from .config import settings
from .context import set_run_id
from .faults import SimulatedCrash
from .logging_config import get_logger

logger = get_logger(__name__)


async def recover_orphans(graph) -> list[dict[str, Any]]:
    outcomes: list[dict[str, Any]] = []
    for run in await runs.claim_orphans():
        run_id = run["run_id"]
        set_run_id(run_id)
        try:
            if run["attempts"] > settings.max_recovery_attempts:
                # A run that crashes the process every time it is resumed
                # must not take the service down in a loop.
                resp = await runner.fail(
                    run_id, "recovery_attempts_exhausted",
                    f"gave up after {run['attempts'] - 1} recovery attempts",
                )
                outcomes.append({"run_id": run_id, "path": "gave_up", "status": resp.status})
                continue
            state = await graph.aget_state(runner.config_for(run_id))
            has_checkpoint = bool(state and state.values)
            if not has_checkpoint:
                path = "restart_from_request"
            elif state.next and runner._pending_interrupt(state) is not None:
                recorded = await runner.recorded_decision(run_id, runner._pending_interrupt(state))
                path = "resume_with_recorded_decision" if recorded else "await_human"
            elif state.next:
                path = "resume_from_checkpoint"
            else:
                path = "settle_status"
            await audit.record(
                "run_recovered", data={"path": path, "attempt": run["attempts"]}, actor="system:recovery"
            )

            if path == "restart_from_request":
                resp = await runner.drive(graph, run_id, runner.initial_state(run))
            elif path == "resume_from_checkpoint":
                resp = await runner.drive(graph, run_id, None)
            elif path == "resume_with_recorded_decision":
                resp = await runner.drive(graph, run_id, Command(resume=recorded))
            else:
                resp = await runner.settle(graph, run_id)
            outcomes.append({"run_id": run_id, "path": path, "status": resp.status})
        except SimulatedCrash:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad run must not block the rest
            logger.exception("recovery failed", extra={"run_id": run_id})
            await runs.transition(
                run_id, runs.FAILED, error=f"recovery: {type(exc).__name__}: {exc}", error_code="internal"
            )
            outcomes.append({"run_id": run_id, "path": "error", "status": runs.FAILED})
    if outcomes:
        logger.info("recovered orphaned runs", extra={"count": len(outcomes)})
    return outcomes
