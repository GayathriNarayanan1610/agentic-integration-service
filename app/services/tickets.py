"""Ticket system-of-record (tool #3: write) + approval bookkeeping.

The create is *idempotent*: it relies on a UNIQUE constraint on idempotency_key
and INSERT ... ON CONFLICT DO NOTHING, so a retried or duplicated action can
never create two tickets for the same source event. This is the single most
important guardrail for an agent that takes real-world actions.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..config import settings
from ..db import async_session
from ..models import ApprovalRequest, Ticket


def _ticket_dict(t: Ticket) -> dict[str, Any]:
    return {
        "id": str(t.id),
        "run_id": str(t.run_id) if t.run_id else None,
        "idempotency_key": t.idempotency_key,
        "customer_id": t.customer_id,
        "subject": t.subject,
        "priority": t.priority,
        "value": t.value,
        "status": t.status,
        "created_at": t.created_at.isoformat() if t.created_at else None,
    }


async def create_ticket_idempotent(
    *,
    run_id: str,
    idempotency_key: str,
    customer_id: str,
    subject: str,
    description: str,
    priority: str,
    value: float,
) -> tuple[dict[str, Any], bool]:
    """Insert a ticket if one does not already exist for this idempotency key.

    Returns (ticket, created). `created` is False when the key already existed,
    in which case the original ticket is returned unchanged.
    """
    async with async_session() as session:
        stmt = (
            pg_insert(Ticket)
            .values(
                run_id=uuid.UUID(run_id),
                idempotency_key=idempotency_key,
                customer_id=customer_id,
                subject=subject,
                description=description,
                priority=priority,
                value=value,
                status="open",
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
        )
        result = await session.execute(stmt)
        created = result.rowcount == 1
        await session.commit()

        row = (
            await session.execute(
                select(Ticket).where(Ticket.idempotency_key == idempotency_key)
            )
        ).scalar_one()
        return _ticket_dict(row), created


async def get_ticket(ticket_id: str) -> dict[str, Any] | None:
    async with async_session() as session:
        row = (
            await session.execute(select(Ticket).where(Ticket.id == uuid.UUID(ticket_id)))
        ).scalar_one_or_none()
    return _ticket_dict(row) if row else None


async def list_tickets_by_key(idempotency_key: str) -> list[dict[str, Any]]:
    async with async_session() as session:
        rows = (
            await session.execute(select(Ticket).where(Ticket.idempotency_key == idempotency_key))
        ).scalars().all()
    return [_ticket_dict(r) for r in rows]


async def list_tickets_for_run(run_id: str) -> list[dict[str, Any]]:
    async with async_session() as session:
        rows = (
            await session.execute(select(Ticket).where(Ticket.run_id == uuid.UUID(run_id)))
        ).scalars().all()
    return [_ticket_dict(r) for r in rows]


# --------------------------------------------------------------------------- #
# Approval bookkeeping (durable record behind the human-in-the-loop gate)
# --------------------------------------------------------------------------- #
async def upsert_approval(
    *,
    run_id: str,
    tool_call_id: str,
    tool_name: str,
    proposal: dict,
    reason: str,
    args_hash: str | None = None,
) -> bool:
    """Idempotently record that an approval was requested.

    Returns True only when a new record was inserted. Idempotent because the
    approval node is re-executed when the graph resumes; ON CONFLICT DO NOTHING
    keeps the original 'pending' record — and the hash of the arguments the
    human was shown — intact, and returns False on re-entry.
    """
    async with async_session() as session:
        stmt = (
            pg_insert(ApprovalRequest)
            .values(
                run_id=uuid.UUID(run_id),
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                proposal=proposal,
                reason=reason,
                status="pending",
                args_hash=args_hash,
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=settings.approval_ttl_seconds),
            )
            .on_conflict_do_nothing(index_elements=["run_id", "tool_call_id"])
        )
        result = await session.execute(stmt)
        await session.commit()
        return result.rowcount == 1


async def resolve_approval(
    *, run_id: str, tool_call_id: str, approved: bool, approver: str, note: str | None
) -> bool:
    """Record the human decision. Returns True only on the first resolution.

    Guarded on status='pending' and on the approval not having expired, so when
    a resumed node re-executes this line the original decision stands, no
    second "resolved" event is written, and a late click cannot revive an
    expired approval.
    """
    async with async_session() as session:
        result = await session.execute(
            update(ApprovalRequest)
            .where(
                ApprovalRequest.run_id == uuid.UUID(run_id),
                ApprovalRequest.tool_call_id == tool_call_id,
                ApprovalRequest.status == "pending",
                (ApprovalRequest.expires_at.is_(None)) | (ApprovalRequest.expires_at > func.now()),
            )
            .values(
                status="approved" if approved else "rejected",
                approver=approver,
                note=note,
                resolved_at=datetime.now(timezone.utc),
            )
        )
        await session.commit()
        return result.rowcount == 1


async def expire_approval(*, run_id: str, tool_call_id: str) -> bool:
    """Mark a pending approval expired if its TTL has passed (first call wins)."""
    async with async_session() as session:
        result = await session.execute(
            update(ApprovalRequest)
            .where(
                ApprovalRequest.run_id == uuid.UUID(run_id),
                ApprovalRequest.tool_call_id == tool_call_id,
                ApprovalRequest.status == "pending",
                ApprovalRequest.expires_at <= func.now(),
            )
            .values(
                status="expired",
                approver=EXPIRY_APPROVER,
                note="approval expired before a decision was made",
                resolved_at=datetime.now(timezone.utc),
            )
        )
        await session.commit()
        return result.rowcount == 1


EXPIRY_APPROVER = "system:approval_ttl"


def _approval_dict(row: ApprovalRequest) -> dict[str, Any]:
    return {
        "run_id": str(row.run_id),
        "tool_call_id": row.tool_call_id,
        "tool_name": row.tool_name,
        "proposal": row.proposal,
        "reason": row.reason,
        "status": row.status,
        "approver": row.approver,
        "note": row.note,
        "args_hash": row.args_hash,
        "expires_at": row.expires_at,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def is_overdue(record: dict[str, Any] | None) -> bool:
    expires = (record or {}).get("expires_at")
    return bool(
        record and record["status"] == "pending" and expires and expires <= datetime.now(timezone.utc)
    )


async def get_approval(*, run_id: str, tool_call_id: str) -> dict[str, Any] | None:
    async with async_session() as session:
        row = (
            await session.execute(
                select(ApprovalRequest).where(
                    ApprovalRequest.run_id == uuid.UUID(run_id),
                    ApprovalRequest.tool_call_id == tool_call_id,
                )
            )
        ).scalar_one_or_none()
    return _approval_dict(row) if row else None


async def get_pending_approval_for_run(run_id: str) -> dict[str, Any] | None:
    async with async_session() as session:
        row = (
            await session.execute(
                select(ApprovalRequest)
                .where(ApprovalRequest.run_id == uuid.UUID(run_id), ApprovalRequest.status == "pending")
                .order_by(ApprovalRequest.created_at.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
    return _approval_dict(row) if row else None


async def run_has_expired_approval(run_id: str) -> bool:
    async with async_session() as session:
        count = (
            await session.execute(
                select(func.count())
                .select_from(ApprovalRequest)
                .where(ApprovalRequest.run_id == uuid.UUID(run_id), ApprovalRequest.status == "expired")
            )
        ).scalar_one()
    return count > 0


async def list_overdue_approvals(limit: int = 100) -> list[dict[str, Any]]:
    async with async_session() as session:
        rows = (
            await session.execute(
                select(ApprovalRequest)
                .where(ApprovalRequest.status == "pending", ApprovalRequest.expires_at <= func.now())
                .order_by(ApprovalRequest.expires_at.asc())
                .limit(limit)
            )
        ).scalars().all()
    return [_approval_dict(r) for r in rows]


def decision_from_record(record: dict[str, Any] | None) -> dict[str, Any] | None:
    """The human decision as stored, or None if still pending.

    An expired approval reads as a rejection by the system.
    """
    if not record or record["status"] == "pending":
        return None
    return {
        "approved": record["status"] == "approved",
        "approver": record["approver"] or "unknown",
        "note": record["note"],
        "expired": record["status"] == "expired",
    }


async def list_pending_approvals() -> list[dict[str, Any]]:
    async with async_session() as session:
        rows = (
            await session.execute(
                select(ApprovalRequest)
                .where(ApprovalRequest.status == "pending")
                .order_by(ApprovalRequest.created_at.asc())
            )
        ).scalars().all()
    out = []
    for r in rows:
        d = _approval_dict(r)
        out.append(
            {
                k: (v.isoformat() if isinstance(v, datetime) else v)
                for k, v in d.items()
                if k not in ("status", "approver", "note")
            }
        )
    return out
