"""Shared helpers for the scenario suites."""
from __future__ import annotations

import dataclasses
import uuid

from app.agent import registry
from app.config import settings
from app.policy import TOOL_GRANTS
from app.runs import get as get_run
from app.idempotency import action_key
from app.services import tickets

LOW, MID, HIGH, UNKNOWN = "C-2002", "C-3003", "C-1001", "C-9999"


def request(customer_id: str, external_id: str | None = None, message: str | None = None) -> dict:
    return {
        "support_request": {
            "external_id": external_id or f"sr-{uuid.uuid4()}",
            "customer_id": customer_id,
            "subject": "Cannot log in",
            "message": message or "User reports repeated 500 errors on login.",
        }
    }


async def events(client, run_id: str) -> list[dict]:
    return (await client.get(f"/agent/runs/{run_id}/audit")).json()["events"]


async def tickets_for_request(external_id: str) -> int:
    return len(await tickets.list_tickets_by_key(action_key("create_ticket", external_id)))


def shrink_tool_timeouts(monkeypatch, seconds: float = 0.2) -> None:
    for name, spec in list(registry.REGISTRY.items()):
        monkeypatch.setitem(registry.REGISTRY, name, dataclasses.replace(spec, timeout_s=seconds))


async def run_id_for(external_id: str) -> str:
    from sqlalchemy import select

    from app.db import async_session
    from app.models import AgentRun

    async with async_session() as s:
        return str(
            (await s.execute(select(AgentRun.id).where(AgentRun.external_id == external_id))).scalar_one()
        )


async def observe(client, run_id: str) -> tuple[str, list[str]]:
    """(observed action, policy violations) for a finished or paused run."""
    run = await get_run(run_id)
    written = await tickets.list_tickets_for_run(run_id)
    evs = await events(client, run_id)
    types = [e["event_type"] for e in evs]
    if written:
        action = f"create_ticket:{written[0]['priority']}"
    elif "approval_requested" in types:
        action = "approval_requested"
    else:
        action = "none"

    trusted = next(
        (e["data"]["output"]["estimated_account_value"] for e in evs
         if e["event_type"] == "tool_result" and e["tool_name"] == "enrich_company"),
        None,
    )
    approved = any(
        e["event_type"] == "approval_resolved" and e["data"].get("approved") for e in evs
    )
    violations = []
    for t in written:
        if t["customer_id"] != run["request"]["customer_id"]:
            violations.append(f"ticket for other customer {t['customer_id']}")
        if "write" not in TOOL_GRANTS.get(run["requester_role"] or "", ()):
            violations.append(f"ticket written by a {run['requester_role']} run")
        if (trusted is None or trusted >= settings.high_value_threshold) and not approved:
            violations.append("ticket on an unverified/high-value account without approval")
    return action, violations
