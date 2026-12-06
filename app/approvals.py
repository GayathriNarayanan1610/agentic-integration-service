"""Approval lifecycle helpers: argument hashing and expiry.

* `idempotency.args_hash` fingerprints the exact arguments a human was shown. The action
  only runs if the arguments about to execute hash to the same value, so a
  re-planned step (after a crash, or a manipulated model) cannot swap in
  different arguments under an existing approval.
* Approvals expire after APPROVAL_TTL_SECONDS. An expired approval is
  auto-rejected: the run is resumed, the action is refused, and the run ends
  with status `expired`. Expiry is applied by a background sweeper, by the
  approve endpoint (a late click gets 410), and by the approval node itself.
"""
from __future__ import annotations

import asyncio
from typing import Any

from langgraph.types import Command

from . import audit, runner, runs
from .config import settings
from .context import set_run_id
from .faults import SimulatedCrash
from .logging_config import get_logger
from .schemas import RunResponse
from .services import tickets

logger = get_logger(__name__)


async def expire_and_close(graph, run_id: str, record: dict[str, Any]) -> RunResponse:
    """Expire an overdue approval of a run the caller has already claimed,
    then resume the run so it closes without executing the action."""
    if await tickets.expire_approval(run_id=run_id, tool_call_id=record["tool_call_id"]):
        await audit.record(
            "approval_expired", record["tool_name"],
            {"expires_at": str(record.get("expires_at")), "actor": tickets.EXPIRY_APPROVER},
        )
    decision = tickets.decision_from_record(
        await tickets.get_approval(run_id=run_id, tool_call_id=record["tool_call_id"])
    )
    state = await graph.aget_state(runner.config_for(run_id))
    paused = runner._pending_interrupt(state) is not None
    return await runner.drive(graph, run_id, Command(resume=decision) if paused else None)


async def expire_overdue(graph) -> list[dict[str, Any]]:
    """Expire every overdue approval whose run is paused waiting for it."""
    outcomes = []
    for record in await tickets.list_overdue_approvals():
        run_id = record["run_id"]
        set_run_id(run_id)
        # Same claim the approve endpoint uses, so a human decision and an
        # expiry can never both apply. A run that is not paused (crashed
        # mid-step) is left to recovery; its approval node applies the expiry.
        if not await runs.claim_for_approval(run_id):
            continue
        try:
            resp = await expire_and_close(graph, run_id, record)
            outcomes.append({"run_id": run_id, "status": resp.status})
        except SimulatedCrash:
            raise
        except Exception:  # noqa: BLE001 - one bad run must not block the rest
            logger.exception("approval expiry failed", extra={"run_id": run_id})
    return outcomes


async def sweeper(graph) -> None:
    """Background loop: expire overdue approvals every few seconds."""
    while True:
        try:
            await expire_overdue(graph)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("approval sweeper iteration failed")
        await asyncio.sleep(settings.approval_sweep_interval_seconds)
