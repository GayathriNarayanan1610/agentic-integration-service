"""End-to-end tests of the whole agent in mock LLM mode.

Requires a reachable Postgres (DATABASE_URL). Skips cleanly if there isn't one,
so `pytest` still passes on a laptop without a DB. Under docker-compose:

    docker compose run --rm api pytest -q

Covers the three guardrails that make this project worth talking about:
  * idempotency      - re-submitting the same request never double-creates
  * human-in-the-loop- high-value tickets pause for approval (approve + reject)
  * audit trail      - every decision and tool call is recorded
"""
from __future__ import annotations

import uuid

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


async def test_low_value_autocreates(client):
    # Globex (globex.com) is a low-value account -> no approval needed.
    ext = f"sr-{uuid.uuid4()}"
    resp = await client.post("/agent/runs", json=_request("C-2002", ext))
    body = resp.json()
    assert body["status"] == "completed"
    assert len(body["tickets"]) == 1
    assert body["tickets"][0]["priority"] in {"normal", "high"}


async def test_idempotent_resubmit_creates_no_duplicate(client):
    ext = f"sr-{uuid.uuid4()}"
    first = (await client.post("/agent/runs", json=_request("C-2002", ext))).json()
    second = (await client.post("/agent/runs", json=_request("C-2002", ext))).json()
    # Same external_id -> the second submission matches the existing run and
    # starts no new work; it reports the same ticket.
    assert second["deduplicated"] is True
    assert second["run_id"] == first["run_id"]
    assert first["tickets"][0]["id"] == second["tickets"][0]["id"]


async def test_high_value_requires_approval_then_creates(client):
    # Acme (acme.io) is a high-value account -> must pause for approval.
    ext = f"sr-{uuid.uuid4()}"
    started = (await client.post("/agent/runs", json=_request("C-1001", ext))).json()
    assert started["status"] == "awaiting_approval"
    run_id = started["run_id"]

    # It should be visible in the human queue.
    pending = (await client.get("/agent/approvals")).json()["pending"]
    assert any(p["run_id"] == run_id for p in pending)

    # Approve it -> the ticket gets created.
    done = (
        await client.post(
            f"/agent/runs/{run_id}/approve",
            json={"approved": True, "approver": "ops-lead@corp", "note": "VIP, proceed"},
            headers=APPROVER,
        )
    ).json()
    assert done["status"] == "completed"
    assert len(done["tickets"]) == 1

    events = (await client.get(f"/agent/runs/{run_id}/audit")).json()["events"]
    types = [e["event_type"] for e in events]
    assert "approval_requested" in types
    assert "approval_resolved" in types


async def test_high_value_rejected_creates_no_ticket(client):
    ext = f"sr-{uuid.uuid4()}"
    started = (await client.post("/agent/runs", json=_request("C-1001", ext))).json()
    run_id = started["run_id"]
    done = (
        await client.post(
            f"/agent/runs/{run_id}/approve",
            json={"approved": False, "approver": "ops-lead@corp", "note": "duplicate of INC-42"},
            headers=APPROVER,
        )
    ).json()
    assert done["status"] == "completed"
    assert done["tickets"] == []  # rejected -> escalated, nothing created


async def test_run_status_endpoint(client):
    ext = f"sr-{uuid.uuid4()}"
    started = (await client.post("/agent/runs", json=_request("C-1001", ext))).json()
    status = (await client.get(f"/agent/runs/{started['run_id']}")).json()
    assert status["status"] == "awaiting_approval"
    assert status["approval"]["tool"] == "create_ticket"
    assert (await client.get(f"/agent/runs/{uuid.uuid4()}")).status_code == 404


async def test_second_approval_is_refused(client):
    ext = f"sr-{uuid.uuid4()}"
    run_id = (await client.post("/agent/runs", json=_request("C-1001", ext))).json()["run_id"]
    decision = {"approved": True, "approver": "ops-lead@corp"}
    assert (await client.post(f"/agent/runs/{run_id}/approve", json=decision, headers=APPROVER)).status_code == 200
    again = await client.post(f"/agent/runs/{run_id}/approve", json=decision, headers=APPROVER)
    assert again.status_code == 409


async def test_approve_unknown_run_is_404(client):
    resp = await client.post(
        f"/agent/runs/{uuid.uuid4()}/approve", json={"approved": True, "approver": "x"}, headers=APPROVER
    )
    assert resp.status_code == 404


async def test_unknown_customer_fails_cleanly_without_ticket(client):
    ext = f"sr-{uuid.uuid4()}"
    body = (await client.post("/agent/runs", json=_request("C-9999", ext))).json()
    events = (await client.get(f"/agent/runs/{body['run_id']}/audit")).json()["events"]
    errors = [e for e in events if e["event_type"] == "tool_error"]
    assert errors and errors[0]["data"]["error_code"] == "not_found"
    assert body["tickets"] == []
