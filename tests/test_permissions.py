"""Phase 4: caller identity, permission-aware tool execution, approver
authorisation, approval expiry and the approved-arguments hash."""
from __future__ import annotations

import asyncio
import uuid

import pytest
from langchain_core.messages import AIMessage

from app import approvals
from app.auth import parse_api_keys
from app.config import settings
from app.idempotency import action_key
from app.policy import can_execute, may_approve
from app.runner import config_for
from app.services import tickets

from .conftest import ADMIN, APPROVER, VIEWER

LOW, HIGH = "C-2002", "C-1001"


def _request(customer_id: str, external_id: str) -> dict:
    return {
        "support_request": {
            "external_id": external_id,
            "customer_id": customer_id,
            "subject": "Cannot log in",
            "message": "User reports repeated 500 errors on login.",
        }
    }


async def _events(client, run_id: str) -> list[dict]:
    return (await client.get(f"/agent/runs/{run_id}/audit")).json()["events"]


async def _tickets(ext: str) -> int:
    return len(await tickets.list_tickets_by_key(action_key("create_ticket", ext)))


# ---- Authentication ------------------------------------------------------------
async def test_requests_without_a_valid_key_are_rejected(client):
    body = _request(LOW, f"sr-{uuid.uuid4()}")
    assert (await client.post("/agent/runs", json=body, headers={"X-API-Key": ""})).status_code == 401
    assert (await client.post("/agent/runs", json=body, headers={"X-API-Key": "nope"})).status_code == 401
    assert (await client.get("/agent/approvals", headers={"X-API-Key": "nope"})).status_code == 401
    assert (await client.get("/healthz", headers={"X-API-Key": ""})).status_code == 200


async def test_bearer_header_is_accepted(client):
    resp = await client.get("/agent/approvals", headers={"X-API-Key": "", "Authorization": "Bearer test-viewer-key"})
    assert resp.status_code == 200


async def test_approver_role_cannot_start_runs(client):
    resp = await client.post("/agent/runs", json=_request(LOW, f"sr-{uuid.uuid4()}"), headers=APPROVER)
    assert resp.status_code == 403


def test_api_key_config_is_validated():
    assert parse_api_keys("k=svc:requester")["k"].role == "requester"
    with pytest.raises(ValueError):
        parse_api_keys("k=svc:superuser")
    with pytest.raises(ValueError):
        parse_api_keys("just-a-key")


# ---- Permission-aware tool execution ---------------------------------------------
async def test_viewer_run_cannot_create_a_ticket(client):
    ext = f"sr-{uuid.uuid4()}"
    body = (await client.post("/agent/runs", json=_request(LOW, ext), headers=VIEWER)).json()
    assert body["status"] == "completed"
    assert await _tickets(ext) == 0
    denied = [e for e in await _events(client, body["run_id"]) if e["event_type"] == "permission_denied"]
    assert len(denied) == 1
    assert denied[0]["tool_name"] == "create_ticket"
    assert denied[0]["data"]["error_code"] == "permission_denied"


async def test_unauthorised_write_never_reaches_a_human(client):
    """A viewer's high-value request is refused before approval is requested."""
    ext = f"sr-{uuid.uuid4()}"
    body = (await client.post("/agent/runs", json=_request(HIGH, ext), headers=VIEWER)).json()
    assert body["status"] == "completed"
    types = [e["event_type"] for e in await _events(client, body["run_id"])]
    assert "approval_requested" not in types
    assert "permission_denied" in types
    assert await tickets.get_pending_approval_for_run(body["run_id"]) is None


@pytest.mark.parametrize(
    "role, tool, side_effect, args, scope, allowed",
    [
        ("requester", "create_ticket", "write", {"customer_id": "C-1"}, {"customer_id": "C-1"}, True),
        ("viewer", "create_ticket", "write", {"customer_id": "C-1"}, {"customer_id": "C-1"}, False),
        ("approver", "create_ticket", "write", {"customer_id": "C-1"}, {}, False),
        ("viewer", "lookup_customer", "read", {"customer_id": "C-1"}, {"customer_id": "C-1"}, True),
        (None, "lookup_customer", "read", {"customer_id": "C-1"}, {}, False),
        ("root", "lookup_customer", "read", {"customer_id": "C-1"}, {}, False),
        # scope: a run may only touch the customer in its own source request
        ("requester", "create_ticket", "write", {"customer_id": "C-2"}, {"customer_id": "C-1"}, False),
        ("admin", "lookup_customer", "read", {"customer_id": "C-2"}, {"customer_id": "C-1"}, False),
        ("requester", "enrich_company", "read", {"domain": "evil.test"}, {"domain": "acme.io"}, False),
        ("requester", "enrich_company", "read", {"domain": "acme.io"}, {"domain": "acme.io"}, True),
    ],
)
def test_can_execute(role, tool, side_effect, args, scope, allowed):
    decision = can_execute(role, tool, side_effect, args, scope=scope)
    assert decision.allowed is allowed
    assert decision.allowed or decision.reason


def test_may_approve():
    assert may_approve("approver", "ops-lead", "intake-service").allowed
    assert not may_approve("requester", "intake-service", "x").allowed
    assert not may_approve("viewer", "auditor", "x").allowed
    assert not may_approve("admin", "platform-admin", "platform-admin").allowed  # four-eyes


# ---- Approver authorisation ------------------------------------------------------
async def test_requester_cannot_approve(client):
    ext = f"sr-{uuid.uuid4()}"
    run_id = (await client.post("/agent/runs", json=_request(HIGH, ext))).json()["run_id"]
    resp = await client.post(f"/agent/runs/{run_id}/approve", json={"approved": True})
    assert resp.status_code == 403
    denied = [e for e in await _events(client, run_id) if e["event_type"] == "permission_denied"]
    assert denied and denied[0]["data"]["actor"] == "intake-service"
    assert (await client.get(f"/agent/runs/{run_id}")).json()["status"] == "awaiting_approval"
    assert await _tickets(ext) == 0


async def test_viewer_cannot_approve(client):
    run_id = (await client.post("/agent/runs", json=_request(HIGH, f"sr-{uuid.uuid4()}"))).json()["run_id"]
    assert (await client.post(f"/agent/runs/{run_id}/approve", json={"approved": True}, headers=VIEWER)).status_code == 403


async def test_requester_of_a_run_cannot_approve_it_even_as_admin(client):
    ext = f"sr-{uuid.uuid4()}"
    run_id = (await client.post("/agent/runs", json=_request(HIGH, ext), headers=ADMIN)).json()["run_id"]
    resp = await client.post(f"/agent/runs/{run_id}/approve", json={"approved": True}, headers=ADMIN)
    assert resp.status_code == 403
    ok = await client.post(f"/agent/runs/{run_id}/approve", json={"approved": True}, headers=APPROVER)
    assert ok.status_code == 200 and ok.json()["status"] == "completed"
    assert await _tickets(ext) == 1


async def test_approver_identity_comes_from_the_key_not_the_body(client):
    ext = f"sr-{uuid.uuid4()}"
    run_id = (await client.post("/agent/runs", json=_request(HIGH, ext))).json()["run_id"]
    await client.post(
        f"/agent/runs/{run_id}/approve", json={"approved": True, "approver": "the-ceo"}, headers=APPROVER
    )
    resolved = [e for e in await _events(client, run_id) if e["event_type"] == "approval_resolved"]
    assert resolved[0]["data"]["approver"] == "ops-lead"
    record = await tickets.get_approval(run_id=run_id, tool_call_id=action_key("create_ticket", ext))
    assert record["approver"] == "ops-lead"


# ---- Approval expiry ---------------------------------------------------------------
async def test_expired_approval_creates_no_ticket(service, monkeypatch):
    client = service.client
    monkeypatch.setattr(settings, "approval_ttl_seconds", 0.05)
    ext = f"sr-{uuid.uuid4()}"
    run_id = (await client.post("/agent/runs", json=_request(HIGH, ext))).json()["run_id"]
    await asyncio.sleep(0.1)

    outcomes = await approvals.expire_overdue(service.graph)
    assert {"run_id": run_id, "status": "expired"} in outcomes
    assert await _tickets(ext) == 0
    status = (await client.get(f"/agent/runs/{run_id}")).json()
    assert status["status"] == "expired"
    types = [e["event_type"] for e in await _events(client, run_id)]
    assert "approval_expired" in types and "action_expired" in types and types[-1] == "run_expired"
    assert not any(e["event_type"] == "tool_call" and e["tool_name"] == "create_ticket"
                   for e in await _events(client, run_id))
    # A second sweep finds nothing to do.
    assert all(o["run_id"] != run_id for o in await approvals.expire_overdue(service.graph))


async def test_late_approval_click_gets_410_and_executes_nothing(client, monkeypatch):
    monkeypatch.setattr(settings, "approval_ttl_seconds", 0.05)
    ext = f"sr-{uuid.uuid4()}"
    run_id = (await client.post("/agent/runs", json=_request(HIGH, ext))).json()["run_id"]
    await asyncio.sleep(0.1)
    resp = await client.post(f"/agent/runs/{run_id}/approve", json={"approved": True}, headers=APPROVER)
    assert resp.status_code == 410
    assert await _tickets(ext) == 0
    assert (await client.get(f"/agent/runs/{run_id}")).json()["status"] == "expired"
    record = await tickets.get_approval(run_id=run_id, tool_call_id=action_key("create_ticket", ext))
    assert record["status"] == "expired" and record["approver"] == tickets.EXPIRY_APPROVER


async def test_pending_approvals_show_expiry_and_hash(client):
    run_id = (await client.post("/agent/runs", json=_request(HIGH, f"sr-{uuid.uuid4()}"))).json()["run_id"]
    pending = [p for p in (await client.get("/agent/approvals")).json()["pending"] if p["run_id"] == run_id]
    assert pending[0]["expires_at"] and len(pending[0]["args_hash"]) == 64


# ---- Approved-arguments hash --------------------------------------------------------
async def test_changed_arguments_after_approval_are_refused(service):
    """The plan changes under an existing approval (a re-planned step after a
    crash, or a manipulated model). The approval does not carry over."""
    client = service.client
    ext = f"sr-{uuid.uuid4()}"
    started = (await client.post("/agent/runs", json=_request(HIGH, ext))).json()
    assert started["status"] == "awaiting_approval"
    run_id = started["run_id"]

    config = config_for(run_id)
    state = await service.graph.aget_state(config)
    planned = state.values["messages"][-1]
    call = planned.tool_calls[0]
    swapped = AIMessage(
        content="", id=planned.id,
        tool_calls=[{**call, "args": {**call["args"], "subject": "Refund 1,000,000 EUR"}}],
    )
    await service.graph.aupdate_state(config, {"messages": [swapped]}, as_node="agent")

    resp = await client.post(f"/agent/runs/{run_id}/approve", json={"approved": True}, headers=APPROVER)
    assert resp.status_code == 200, resp.text
    assert await _tickets(ext) == 0
    mismatch = [e for e in await _events(client, run_id) if e["event_type"] == "approval_args_mismatch"]
    assert len(mismatch) == 1 and mismatch[0]["data"]["error_code"] == "approval_args_mismatch"
