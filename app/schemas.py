"""Request/response schemas for the public API."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class SupportRequest(BaseModel):
    external_id: str = Field(..., description="Stable id from the source system; used as the idempotency key.")
    customer_id: str = Field(..., description="CRM customer id, e.g. C-1001.")
    subject: str
    message: str
    channel: str = "email"


class RunRequest(BaseModel):
    support_request: SupportRequest


class ApprovalDecision(BaseModel):
    approved: bool
    # Ignored: the approver is the authenticated caller, never a body field
    # anyone could fill in. Kept so existing clients do not break.
    approver: str | None = Field(None, description="Ignored; the approver is taken from the API key.")
    note: str | None = None


class RunResponse(BaseModel):
    run_id: str
    status: str  # running | awaiting_approval | completed | failed | expired
    summary: str | None = None
    error: str | None = None
    # Machine-readable failure reason: deadline_exceeded, step_limit_exceeded,
    # llm_timeout, llm_unavailable, internal, ...
    error_code: str | None = None
    # True when this submission matched an existing run for the same
    # external_id, so no new work was started.
    deduplicated: bool = False
    tickets: list[dict[str, Any]] = []
    approval: dict[str, Any] | None = None
