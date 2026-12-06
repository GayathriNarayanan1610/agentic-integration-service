"""Tool registry: one place that states what each tool is allowed to be.

Before this, "which tools are risky" was decided by checking tool names inside
the graph's router. Now every tool declares its responsibilities up front:

  * side_effect  - "read" tools run freely; "write" tools go through the action
                   node, where approval policy and idempotency apply
  * risk         - informs approval policy and, later, role permissions
  * timeout_s    - hard per-attempt ceiling enforced by the executor
  * max_attempts - how many times a retryable failure (timeout, transport
                   error, 5xx/429) is tried in total. Safe for the write tool
                   too, because its side effect is idempotent server-side
  * owner        - the system of record the tool acts on (for audit and on-call)
  * approval     - pure policy function of (args, ctx): returns a reason if a
                   human must approve this particular call, else None

The graph, the executor, the LLM binding and the tests all read from here, so a
new tool cannot be added without stating these properties.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel

from ..config import settings
from ..policy import requires_approval
from . import tools
from .contracts import CreateTicketInput, EnrichCompanyInput, LookupCustomerInput

SideEffect = Literal["read", "write"]
Risk = Literal["low", "high"]
ApprovalPolicy = Callable[[BaseModel, "tools.ToolContext | None"], "str | None"]


def _ticket_approval(args: BaseModel, ctx: tools.ToolContext | None) -> str | None:
    """Approval is decided on the account value our enrichment tool returned,
    not on the value the model wrote into its arguments: a manipulated model
    that understates the value cannot talk its way past the human gate. If the
    value was never verified, a human must approve."""
    assert isinstance(args, CreateTicketInput)
    threshold = settings.high_value_threshold
    trusted = (ctx.facts if ctx else {}).get("estimated_account_value")
    if trusted is None:
        return "account value not verified by enrichment"
    value = max(float(trusted), args.estimated_value)
    if requires_approval(value, threshold):
        return f"estimated account value {value} >= threshold {threshold}"
    return None


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_model: type[BaseModel]
    impl: Callable[[BaseModel, tools.ToolContext], Awaitable[BaseModel]]
    side_effect: SideEffect
    risk: Risk
    owner: str
    timeout_s: float
    approval: ApprovalPolicy | None = None
    max_attempts: int = 3

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError(f"{self.name}: max_attempts must be >= 1")
        if self.side_effect == "write" and self.risk == "low" and self.approval is not None:
            raise ValueError(f"{self.name}: low-risk tools should not declare an approval policy")

    def approval_reason(self, args: BaseModel, ctx: tools.ToolContext | None = None) -> str | None:
        return self.approval(args, ctx) if self.approval else None


REGISTRY: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in (
        ToolSpec(
            name="lookup_customer",
            description="Look up a customer record in the CRM by customer_id (e.g. 'C-1001').",
            input_model=LookupCustomerInput,
            impl=tools.lookup_customer,
            side_effect="read",
            risk="low",
            owner="crm",
            timeout_s=15.0,
        ),
        ToolSpec(
            name="enrich_company",
            description="Enrich a company by domain; returns firmographics and estimated_account_value.",
            input_model=EnrichCompanyInput,
            impl=tools.enrich_company,
            side_effect="read",
            risk="low",
            owner="enrichment",
            timeout_s=15.0,
        ),
        ToolSpec(
            name="create_ticket",
            description=(
                "Create a support ticket for the customer. Idempotent per source request: "
                "calling it again for the same request returns the existing ticket."
            ),
            input_model=CreateTicketInput,
            impl=tools.create_ticket,
            side_effect="write",
            risk="high",
            owner="ticketing",
            timeout_s=10.0,
            approval=_ticket_approval,
        ),
    )
}


def get(name: str) -> ToolSpec | None:
    return REGISTRY.get(name)


def is_write(name: str) -> bool:
    spec = REGISTRY.get(name)
    # Unknown tools are treated as writes so they hit the stricter path and are
    # rejected there, rather than slipping through the read path.
    return spec is None or spec.side_effect == "write"


async def _schema_only(**_: object) -> None:  # pragma: no cover - never called
    raise RuntimeError("tools are executed through executor.execute, not LangChain")


def langchain_tools() -> list[StructuredTool]:
    """Schemas for `llm.bind_tools`. Execution never goes through these."""
    return [
        StructuredTool.from_function(
            coroutine=_schema_only,
            name=spec.name,
            description=spec.description,
            args_schema=spec.input_model,
        )
        for spec in REGISTRY.values()
    ]
