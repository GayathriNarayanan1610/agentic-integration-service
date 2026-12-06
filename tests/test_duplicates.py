"""Protection against duplicate execution, under concurrency and against a
model that sends the wrong idempotency key."""
from __future__ import annotations

import asyncio
import uuid

from sqlalchemy import func, select

from app.agent import executor
from app.agent.tools import ToolContext
from app.db import async_session
from app.idempotency import action_key
from app.models import AgentRun
from app.services import tickets

from .conftest import APPROVER


def _request(customer_id: str, external_id: str) -> dict:
    return {
        "support_request": {
            "external_id": external_id,
            "customer_id": customer_id,
            "subject": "Cannot log in",
            "message": "User reports repeated 500 errors on login.",
        }
    }


async def _runs_for(external_id: str) -> int:
    async with async_session() as s:
        return (
            await s.execute(select(func.count()).select_from(AgentRun).where(AgentRun.external_id == external_id))
        ).scalar_one()


async def test_ten_simultaneous_submissions_create_one_run_and_one_ticket(client):
    ext = f"sr-{uuid.uuid4()}"
    responses = await asyncio.gather(
        *[client.post("/agent/runs", json=_request("C-2002", ext)) for _ in range(10)]
    )
    bodies = [r.json() for r in responses]
    assert all(r.status_code == 200 for r in responses)
    assert len({b["run_id"] for b in bodies}) == 1
    assert sum(1 for b in bodies if not b["deduplicated"]) == 1
    assert await _runs_for(ext) == 1
    assert len(await tickets.list_tickets_by_key(action_key("create_ticket", ext))) == 1


async def test_five_simultaneous_approvals_execute_once(client):
    ext = f"sr-{uuid.uuid4()}"
    run_id = (await client.post("/agent/runs", json=_request("C-1001", ext))).json()["run_id"]
    decision = {"approved": True, "approver": "ops-lead@corp"}
    responses = await asyncio.gather(
        *[client.post(f"/agent/runs/{run_id}/approve", json=decision, headers=APPROVER) for _ in range(5)]
    )
    codes = sorted(r.status_code for r in responses)
    assert codes == [200, 409, 409, 409, 409]
    assert len(await tickets.list_tickets_by_key(action_key("create_ticket", ext))) == 1
    events = (await client.get(f"/agent/runs/{run_id}/audit")).json()["events"]
    assert sum(e["event_type"] == "approval_resolved" for e in events) == 1


async def test_model_supplied_keys_are_ignored(service):
    """A model that varies the key, or copies another request's key, still
    cannot create a duplicate or collide with someone else's ticket."""
    ext = f"sr-{uuid.uuid4()}"
    other_ext = f"sr-{uuid.uuid4()}"
    ctx = ToolContext(run_id=str(uuid.uuid4()), external_id=ext, role="requester")
    args = {
        "customer_id": "C-2002",
        "subject": "s",
        "description": "d",
        "priority": "normal",
        "estimated_value": 10.0,
    }
    r1 = await executor.execute("create_ticket", {**args, "idempotency_key": "attempt-1"}, ctx)
    r2 = await executor.execute("create_ticket", {**args, "idempotency_key": "attempt-2"}, ctx)
    r3 = await executor.execute("create_ticket", {**args, "idempotency_key": other_ext}, ctx)
    assert r1.status == r2.status == r3.status == "ok"
    assert r1.data["created"] is True
    assert r2.data["created"] is False and r3.data["created"] is False
    assert r1.data["ticket_id"] == r2.data["ticket_id"] == r3.data["ticket_id"]
    assert await tickets.list_tickets_by_key(action_key("create_ticket", other_ext)) == []
