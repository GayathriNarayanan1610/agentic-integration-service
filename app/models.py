"""Database models.

Four tables carry the "enterprise twist":
  * agent_runs        - one row per source request: status, lease, original input
  * tickets           - the system of record, with a UNIQUE idempotency_key
  * audit_events      - append-only log of every decision and tool call
  * approval_requests - durable record of every human-in-the-loop gate
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    Float,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class AgentRun(Base):
    """Durable run record, independent of LangGraph's checkpoint tables.

    * external_id is UNIQUE, so the same source request can only ever start one
      run, however many times it is submitted.
    * status is the queryable lifecycle: running -> awaiting_approval ->
      running -> completed | failed.
    * lease_expires_at marks which instance owns a running run. A run still
      "running" after its lease expires was orphaned by a crash and is resumed.
    * request keeps the original input, so a run that crashed before its first
      checkpoint can still be restarted from scratch.
    * deadline_at bounds the agent's working time. It is pushed back by the
      time spent awaiting approval (paused_at marks the start of that wait),
      so a slow human does not fail the run; the approval TTL bounds that.
    * error_code is the machine-readable reason a run failed
      (deadline_exceeded, step_limit_exceeded, llm_timeout, ...).
    """

    __tablename__ = "agent_runs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)  # = LangGraph thread_id
    external_id: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(30), index=True, default="running")
    request: Mapped[dict] = mapped_column(JSONB, default=dict)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=1)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # Authenticated caller who submitted the request, and their role. The agent
    # runs with that role's tool permissions; that principal may not approve.
    requested_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    requester_role: Mapped[str | None] = mapped_column(String(30), nullable=True)
    # Latest audit hash and event count for this run (detects truncation).
    audit_head: Mapped[str | None] = mapped_column(String(64), nullable=True)
    audit_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Ticket(Base):
    __tablename__ = "tickets"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID | None] = mapped_column(index=True, nullable=True)
    # The idempotency key is what makes a retried "create ticket" action safe:
    # a second insert with the same key is a no-op and returns the original row.
    idempotency_key: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    customer_id: Mapped[str] = mapped_column(String(100))
    subject: Mapped[str] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(Text)
    priority: Mapped[str] = mapped_column(String(20), default="normal")
    value: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(20), default="open")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class AuditEvent(Base):
    """One audit row. Rows of a run are hash-chained; see app/audit.py."""

    __tablename__ = "audit_events"
    __table_args__ = (UniqueConstraint("run_id", "seq", name="uq_audit_run_seq"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(index=True)
    seq: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 1, 2, 3 ... per run
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    event_type: Mapped[str] = mapped_column(String(50))
    tool_name: Mapped[str | None] = mapped_column(String(50), nullable=True)
    actor: Mapped[str | None] = mapped_column(String(120), nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(20), nullable=True)
    trace_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    data: Mapped[dict] = mapped_column(JSONB, default=dict)
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ApprovalRequest(Base):
    __tablename__ = "approval_requests"
    __table_args__ = (
        UniqueConstraint("run_id", "tool_call_id", name="uq_run_toolcall"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(index=True)
    # Holds the action's idempotency key (e.g. "create_ticket:<hash>"), not the
    # LLM's tool_call_id: a re-planned step after a crash gets a new
    # tool_call_id, and must not ask the human to approve the same action twice.
    tool_call_id: Mapped[str] = mapped_column(String(100))
    tool_name: Mapped[str] = mapped_column(String(50))
    proposal: Mapped[dict] = mapped_column(JSONB, default=dict)
    reason: Mapped[str] = mapped_column(String(300), default="")
    # pending -> approved | rejected | expired
    status: Mapped[str] = mapped_column(String(20), default="pending")
    # sha256 of the exact arguments shown to the human. The action only runs
    # if the arguments about to execute hash to the same value.
    args_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approver: Mapped[str | None] = mapped_column(String(120), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
