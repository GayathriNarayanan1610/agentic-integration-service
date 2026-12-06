"""Repository for agent_runs: registration, status transitions, leases.

Every transition is a single conditional UPDATE, so concurrent callers race
safely in the database rather than in Python:
  * register()          - INSERT ... ON CONFLICT (external_id) DO NOTHING
  * claim_for_approval()- only one approval request can move a run out of
                          awaiting_approval
  * claim_orphans()     - only one instance can take over an expired lease
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from .config import settings
from .db import async_session
from .models import AgentRun

RUNNING = "running"
AWAITING_APPROVAL = "awaiting_approval"
COMPLETED = "completed"
FAILED = "failed"
EXPIRED = "expired"  # the approval it was waiting on expired; nothing was executed


def seconds_left(run: dict[str, Any]) -> float | None:
    """Working time the run has left before its deadline (None = no deadline)."""
    deadline = run.get("deadline_at")
    if deadline is None:
        return None
    return (deadline - _now()).total_seconds()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _lease() -> datetime:
    return _now() + timedelta(seconds=settings.run_lease_seconds)


def _as_dict(r: AgentRun) -> dict[str, Any]:
    return {
        "run_id": str(r.id),
        "external_id": r.external_id,
        "status": r.status,
        "request": r.request,
        "attempts": r.attempts,
        "last_error": r.last_error,
        "error_code": r.error_code,
        "requested_by": r.requested_by,
        "requester_role": r.requester_role,
        "deadline_at": r.deadline_at,
        "lease_expires_at": r.lease_expires_at.isoformat() if r.lease_expires_at else None,
    }


async def register(
    external_id: str,
    request: dict[str, Any],
    *,
    requested_by: str | None = None,
    requester_role: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Create the run for a source request, or return the one that exists.

    Returns (run, created). Ten simultaneous submissions of the same request
    produce exactly one run; the other nine get created=False.
    """
    async with async_session() as session:
        result = await session.execute(
            pg_insert(AgentRun)
            .values(
                id=uuid.uuid4(),
                external_id=external_id,
                status=RUNNING,
                request=request,
                lease_expires_at=_lease(),
                attempts=1,
                deadline_at=_now() + timedelta(seconds=settings.run_deadline_seconds),
                requested_by=requested_by,
                requester_role=requester_role,
            )
            .on_conflict_do_nothing(index_elements=["external_id"])
        )
        created = result.rowcount == 1
        await session.commit()
        row = (
            await session.execute(select(AgentRun).where(AgentRun.external_id == external_id))
        ).scalar_one()
        return _as_dict(row), created


async def get(run_id: str) -> dict[str, Any] | None:
    try:
        rid = uuid.UUID(run_id)
    except ValueError:
        return None
    async with async_session() as session:
        row = (await session.execute(select(AgentRun).where(AgentRun.id == rid))).scalar_one_or_none()
    return _as_dict(row) if row else None


async def transition(
    run_id: str,
    to_status: str,
    *,
    from_statuses: tuple[str, ...] | None = None,
    error: str | None = None,
    error_code: str | None = None,
) -> bool:
    """Move a run to `to_status`; returns False if it was not in `from_statuses`.

    Leaving awaiting_approval pushes the deadline back by the time spent
    waiting, so only the agent's own working time counts against it.
    """
    values: dict[str, Any] = {"status": to_status}
    if to_status == RUNNING:
        values["lease_expires_at"] = _lease()
        values["deadline_at"] = case(
            (AgentRun.paused_at.is_not(None), AgentRun.deadline_at + (func.now() - AgentRun.paused_at)),
            else_=AgentRun.deadline_at,
        )
        values["paused_at"] = None
    else:
        values["lease_expires_at"] = None
    if to_status == AWAITING_APPROVAL:
        values["paused_at"] = func.now()
    if error is not None:
        values["last_error"] = error[:2000]
    if error_code is not None:
        values["error_code"] = error_code
    stmt = update(AgentRun).where(AgentRun.id == uuid.UUID(run_id))
    if from_statuses:
        stmt = stmt.where(AgentRun.status.in_(from_statuses))
    async with async_session() as session:
        result = await session.execute(stmt.values(**values))
        await session.commit()
        return result.rowcount == 1


async def renew_lease(run_id: str) -> None:
    async with async_session() as session:
        await session.execute(
            update(AgentRun)
            .where(AgentRun.id == uuid.UUID(run_id), AgentRun.status == RUNNING)
            .values(lease_expires_at=_lease())
        )
        await session.commit()


async def claim_for_approval(run_id: str) -> bool:
    """Atomically move awaiting_approval -> running. Exactly one caller wins."""
    return await transition(run_id, RUNNING, from_statuses=(AWAITING_APPROVAL,))


async def claim_orphans(limit: int = 50) -> list[dict[str, Any]]:
    """Take over running runs whose lease has expired (their owner crashed).

    The WHERE clause is re-checked under the row lock, so if two instances race,
    the second sees the fresh lease and skips the row.
    """
    now = datetime.now(timezone.utc)
    async with async_session() as session:
        candidates = (
            await session.execute(
                select(AgentRun.id)
                .where(AgentRun.status == RUNNING, AgentRun.lease_expires_at <= now)
                .order_by(AgentRun.updated_at.asc())
                .limit(limit)
            )
        ).scalars().all()
        claimed: list[dict[str, Any]] = []
        for rid in candidates:
            row = (
                await session.execute(
                    update(AgentRun)
                    .where(
                        AgentRun.id == rid,
                        AgentRun.status == RUNNING,
                        AgentRun.lease_expires_at <= now,
                    )
                    .values(lease_expires_at=_lease(), attempts=AgentRun.attempts + 1)
                    .returning(AgentRun)
                )
            ).scalar_one_or_none()
            if row is not None:
                claimed.append(_as_dict(row))
        await session.commit()
    return claimed
