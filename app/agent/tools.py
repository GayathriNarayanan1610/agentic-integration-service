"""Tool implementations.

Each tool is a plain async function `(validated_input, ctx) -> output model`.
They contain only the business call. Everything cross-cutting lives elsewhere
on purpose:
  * metadata (side effect, risk, timeout, owner) -> registry.py
  * validation, timeouts, error envelope          -> executor.py
  * retries                                       -> service clients
  * idempotency key                               -> derived server-side here,
                                                     enforced by a DB constraint
  * approval gating and audit                     -> graph nodes
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..faults import maybe_crash
from ..idempotency import action_key
from ..services import crm, enrichment, tickets
from .contracts import (
    CompanyProfile,
    CreateTicketInput,
    CustomerRecord,
    EnrichCompanyInput,
    LookupCustomerInput,
    TicketCreated,
)


@dataclass(frozen=True)
class ToolContext:
    """Trusted facts about the run, supplied by the platform, never by the LLM.

    * actor / role  - who started the run; the agent acts with their permissions
    * scope         - what the run may touch: the request's customer_id and,
                      once looked up, that customer's domain
    * facts         - values produced by our own tools earlier in the run
                      (e.g. the enriched estimated_account_value), which policy
                      trusts over anything the model restates in its arguments
    """

    run_id: str
    external_id: str
    actor: str = ""
    role: str | None = None  # None = unknown caller: every tool is refused
    scope: Mapping[str, Any] = field(default_factory=dict)
    facts: Mapping[str, Any] = field(default_factory=dict)


async def lookup_customer(args: LookupCustomerInput, ctx: ToolContext) -> CustomerRecord:
    return CustomerRecord(**await crm.lookup_customer(args.customer_id))


async def enrich_company(args: EnrichCompanyInput, ctx: ToolContext) -> CompanyProfile:
    return CompanyProfile(**await enrichment.enrich_company(args.domain))


async def create_ticket(args: CreateTicketInput, ctx: ToolContext) -> TicketCreated:
    # Any key the model supplied is ignored (see contracts.CreateTicketInput).
    key = action_key("create_ticket", ctx.external_id)
    ticket, created = await tickets.create_ticket_idempotent(
        run_id=ctx.run_id,
        idempotency_key=key,
        customer_id=args.customer_id,
        subject=args.subject,
        description=args.description,
        priority=args.priority,
        value=args.estimated_value,
    )
    maybe_crash("after_ticket_insert")
    return TicketCreated(ticket_id=ticket["id"], status=ticket["status"], created=created)
