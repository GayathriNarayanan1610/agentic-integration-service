"""Typed contracts for every tool: what the LLM may send, and what comes back.

The LLM's tool-call arguments are untrusted input. Each tool declares a
Pydantic input model, and the executor validates the arguments against it
*before* any service is called. A malformed call (unknown priority, negative
value, extra fields) fails fast with `invalid_input` and never reaches a
system of record.

Every tool returns the same `ToolResult` envelope, so the agent, the audit log
and the API all read results one way, and failures carry a machine-readable
`error_code` plus a `retryable` flag instead of a free-text exception.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Priority = Literal["normal", "high", "urgent"]


class _Strict(BaseModel):
    # Unknown fields are a sign the model is confused or being manipulated.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# --------------------------------------------------------------------------- #
# Inputs
# --------------------------------------------------------------------------- #
class LookupCustomerInput(_Strict):
    customer_id: str = Field(
        ..., min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$",
        description="CRM customer id, e.g. 'C-1001'.",
    )


class EnrichCompanyInput(_Strict):
    domain: str = Field(
        ..., min_length=3, max_length=253,
        pattern=r"^([a-z0-9-]+\.)+[a-z]{2,}$",
        description="Company domain from the CRM record, e.g. 'acme.io'.",
    )


class CreateTicketInput(_Strict):
    customer_id: str = Field(..., min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    subject: str = Field(..., min_length=1, max_length=300)
    description: str = Field(..., min_length=1, max_length=10_000)
    priority: Priority
    estimated_value: float = Field(..., ge=0, le=1_000_000_000)
    idempotency_key: str | None = Field(
        None,
        max_length=200,
        description=(
            "Ignored. The platform derives the idempotency key from the source "
            "request, so the model cannot cause or bypass a duplicate."
        ),
    )


# --------------------------------------------------------------------------- #
# Outputs
# --------------------------------------------------------------------------- #
class CustomerRecord(BaseModel):
    customer_id: str
    name: str
    email: str | None = None
    domain: str
    tier: str


class CompanyProfile(BaseModel):
    model_config = ConfigDict(extra="allow")  # real enrichment APIs add fields

    domain: str
    company_name: str | None = None
    estimated_account_value: float = Field(..., ge=0)


class TicketCreated(BaseModel):
    ticket_id: str
    status: str
    created: bool  # False = the idempotency key already existed (duplicate suppressed)


ErrorCode = Literal[
    "invalid_input",
    "not_found",
    "timeout",
    "upstream_unavailable",
    "approval_args_mismatch",
    "approval_rejected",
    "approval_expired",
    "permission_denied",
    "unknown_tool",
    "internal",
]


class ToolResult(BaseModel):
    status: Literal["ok", "error"]
    data: dict[str, Any] | None = None
    error_code: ErrorCode | None = None
    error: str | None = None
    retryable: bool = False
    # How many attempts the executor made (retries are bounded per tool).
    attempts: int = 1

    @classmethod
    def ok(cls, data: BaseModel | dict[str, Any]) -> "ToolResult":
        payload = data.model_dump() if isinstance(data, BaseModel) else data
        return cls(status="ok", data=payload)

    @classmethod
    def fail(cls, code: ErrorCode, message: str, *, retryable: bool = False) -> "ToolResult":
        return cls(status="error", error_code=code, error=message, retryable=retryable)
