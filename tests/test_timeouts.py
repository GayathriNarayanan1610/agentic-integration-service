"""Phase 3: timeouts, bounded retries, run deadline and step cap.

Each limit must end in a clean, explainable state: the run either recovers by
retrying, or fails with a stable error_code — never hangs, never half-acts.
"""
from __future__ import annotations

import asyncio
import dataclasses
import uuid

import pytest

from app import faults, recovery
from app.agent import executor, registry
from app.agent.tools import ToolContext
from app.config import settings
from app.idempotency import action_key
from app.services import tickets

from .conftest import APPROVER
from .helpers import run_id_for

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


@pytest.fixture
def fast_tools(monkeypatch):
    """Shrink every tool's timeout so timeout scenarios run in milliseconds."""
    for name, spec in list(registry.REGISTRY.items()):
        monkeypatch.setitem(registry.REGISTRY, name, dataclasses.replace(spec, timeout_s=0.2))


async def _events(client, run_id: str) -> list[dict]:
    return (await client.get(f"/agent/runs/{run_id}/audit")).json()["events"]


async def _tickets(ext: str) -> int:
    return len(await tickets.list_tickets_by_key(action_key("create_ticket", ext)))


# ---- Tool timeouts -----------------------------------------------------------
async def test_tool_timeout_is_logged_and_retried(client, fast_tools):
    faults.inject("tool:enrich_company", "timeout", times=1)
    ext = f"sr-{uuid.uuid4()}"
    body = (await client.post("/agent/runs", json=_request(LOW, ext))).json()
    assert body["status"] == "completed"
    assert await _tickets(ext) == 1
    events = await _events(client, body["run_id"])
    timeouts = [e for e in events if e["event_type"] == "tool_timeout"]
    assert len(timeouts) == 1 and timeouts[0]["data"]["will_retry"] is True
    result = next(e for e in events if e["event_type"] == "tool_result" and e["tool_name"] == "enrich_company")
    assert result["data"]["attempts"] == 2


async def test_tool_that_always_times_out_ends_the_run_cleanly(client, fast_tools):
    faults.inject("tool:enrich_company", "timeout", times=None)
    ext = f"sr-{uuid.uuid4()}"
    body = (await client.post("/agent/runs", json=_request(LOW, ext))).json()
    assert body["status"] == "completed"  # the agent summarises the failure
    assert "timeout" in body["summary"]
    assert await _tickets(ext) == 0  # never acted on missing data
    events = await _events(client, body["run_id"])
    timeouts = [e for e in events if e["event_type"] == "tool_timeout"]
    spec = registry.get("enrich_company")
    assert len(timeouts) == spec.max_attempts  # every attempt is audited
    assert timeouts[-1]["data"]["attempts"] == spec.max_attempts


async def test_retries_are_bounded_and_only_for_retryable_errors():
    ctx = ToolContext(run_id=str(uuid.uuid4()), external_id="sr-x", role="requester")
    faults.inject("tool:lookup_customer", "error", times=None)
    try:
        result = await executor.execute("lookup_customer", {"customer_id": "C-1001"}, ctx)
    finally:
        faults.disarm_all()
    assert result.error_code == "upstream_unavailable"
    assert result.attempts == registry.get("lookup_customer").max_attempts

    # not_found is permanent: one attempt only
    result = await executor.execute("lookup_customer", {"customer_id": "C-9999"}, ctx)
    assert result.error_code == "not_found" and result.attempts == 1


async def test_transient_tool_error_is_absorbed_by_a_retry():
    ctx = ToolContext(run_id=str(uuid.uuid4()), external_id="sr-x", role="requester")
    seen: list[int] = []

    async def on_retry(attempt, failed):
        seen.append(attempt)

    faults.inject("tool:lookup_customer", "error", times=2)
    try:
        result = await executor.execute("lookup_customer", {"customer_id": "C-1001"}, ctx, on_retry=on_retry)
    finally:
        faults.disarm_all()
    assert result.status == "ok" and result.attempts == 3
    assert seen == [1, 2]


# ---- LLM timeouts -----------------------------------------------------------
async def test_llm_timeout_is_retried(client, monkeypatch):
    monkeypatch.setattr(settings, "llm_timeout_seconds", 0.2)
    faults.inject("llm", "timeout", times=1)
    ext = f"sr-{uuid.uuid4()}"
    body = (await client.post("/agent/runs", json=_request(LOW, ext))).json()
    assert body["status"] == "completed"
    assert await _tickets(ext) == 1
    retries = [e for e in await _events(client, body["run_id"]) if e["event_type"] == "llm_retry"]
    assert len(retries) == 1 and retries[0]["data"]["error_code"] == "llm_timeout"


async def test_llm_that_never_answers_fails_the_run(client, monkeypatch):
    monkeypatch.setattr(settings, "llm_timeout_seconds", 0.1)
    faults.inject("llm", "timeout", times=None)
    ext = f"sr-{uuid.uuid4()}"
    body = (await client.post("/agent/runs", json=_request(LOW, ext))).json()
    assert body["status"] == "failed"
    assert body["error_code"] == "llm_timeout"
    status = (await client.get(f"/agent/runs/{body['run_id']}")).json()
    assert status["status"] == "failed" and status["error_code"] == "llm_timeout"
    assert await _tickets(ext) == 0


async def test_llm_connection_errors_fail_with_llm_unavailable(client, monkeypatch):
    faults.inject("llm", "error", times=None)
    body = (await client.post("/agent/runs", json=_request(LOW, f"sr-{uuid.uuid4()}"))).json()
    assert body["status"] == "failed" and body["error_code"] == "llm_unavailable"


# ---- Whole-run deadline and step cap ------------------------------------------
async def test_run_deadline_stops_a_stuck_run(client, monkeypatch):
    monkeypatch.setattr(settings, "run_deadline_seconds", 0.3)
    monkeypatch.setattr(settings, "llm_timeout_seconds", 30)  # the deadline fires first
    faults.inject("llm", "timeout", times=None)
    ext = f"sr-{uuid.uuid4()}"
    body = (await client.post("/agent/runs", json=_request(LOW, ext))).json()
    assert body["status"] == "failed"
    assert body["error_code"] == "deadline_exceeded"
    events = await _events(client, body["run_id"])
    assert events[-1]["event_type"] == "run_failed"
    assert events[-1]["data"]["error_code"] == "deadline_exceeded"


async def test_time_waiting_for_a_human_does_not_count_against_the_deadline(client, monkeypatch):
    monkeypatch.setattr(settings, "run_deadline_seconds", 1.0)
    ext = f"sr-{uuid.uuid4()}"
    started = (await client.post("/agent/runs", json=_request(HIGH, ext))).json()
    assert started["status"] == "awaiting_approval"
    await asyncio.sleep(1.3)  # the human takes longer than the whole working budget
    done = (
        await client.post(
            f"/agent/runs/{started['run_id']}/approve", json={"approved": True}, headers=APPROVER
        )
    ).json()
    assert done["status"] == "completed", done
    assert await _tickets(ext) == 1


async def test_step_cap_stops_a_looping_agent(client, monkeypatch):
    monkeypatch.setattr(settings, "max_graph_steps", 3)  # a normal run needs 7
    ext = f"sr-{uuid.uuid4()}"
    body = (await client.post("/agent/runs", json=_request(LOW, ext))).json()
    assert body["status"] == "failed"
    assert body["error_code"] == "step_limit_exceeded"
    assert await _tickets(ext) == 0


# ---- Recovery is bounded too ----------------------------------------------------
async def test_recovery_gives_up_after_max_attempts(service, monkeypatch):
    monkeypatch.setattr(settings, "run_lease_seconds", 0)
    monkeypatch.setattr(settings, "max_recovery_attempts", 0)
    faults.arm("after_read_tool")
    ext = f"sr-{uuid.uuid4()}"
    with pytest.raises(BaseException):
        await service.client.post("/agent/runs", json=_request(LOW, ext))
    run_id = await run_id_for(ext)
    await service.restart()
    outcomes = await recovery.recover_orphans(service.graph)
    assert {"run_id": run_id, "path": "gave_up", "status": "failed"} in outcomes
    status = (await service.client.get(f"/agent/runs/{run_id}")).json()
    assert status["status"] == "failed"
    assert status["error_code"] == "recovery_attempts_exhausted"


def test_registry_declares_retry_budget():
    for spec in registry.REGISTRY.values():
        assert spec.max_attempts >= 1 and spec.timeout_s > 0
    with pytest.raises(ValueError):
        dataclasses.replace(registry.get("lookup_customer"), max_attempts=0)
