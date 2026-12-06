"""Shared helpers for the scenario suites."""
from __future__ import annotations

import dataclasses
import uuid

from app.agent import registry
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
