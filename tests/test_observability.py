"""Phase 5: every run has the expected, attributable sequence of audit events,
linked to its trace, and the hash chain detects tampering."""
from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import text

from app import audit, faults, recovery, tracing
from app.config import settings
from app.context import set_run_id
from app.db import async_session

from .conftest import APPROVER

LOW, HIGH = "C-2002", "C-1001"

LOW_VALUE_SEQUENCE = [
    ("run_started", None, "intake-service", "ok"),
    ("llm_decision", None, "agent", "ok"),
    ("tool_call", "lookup_customer", "agent", "ok"),
    ("tool_result", "lookup_customer", "agent", "ok"),
    ("llm_decision", None, "agent", "ok"),
    ("tool_call", "enrich_company", "agent", "ok"),
    ("tool_result", "enrich_company", "agent", "ok"),
    ("llm_decision", None, "agent", "ok"),
    ("tool_call", "create_ticket", "agent", "ok"),
    ("tool_result", "create_ticket", "agent", "ok"),
    ("llm_final", None, "agent", "ok"),
    ("run_completed", None, "system", "ok"),
]

APPROVED_SEQUENCE = [
    ("run_started", None, "intake-service", "ok"),
    ("llm_decision", None, "agent", "ok"),
    ("tool_call", "lookup_customer", "agent", "ok"),
    ("tool_result", "lookup_customer", "agent", "ok"),
    ("llm_decision", None, "agent", "ok"),
    ("tool_call", "enrich_company", "agent", "ok"),
    ("tool_result", "enrich_company", "agent", "ok"),
    ("llm_decision", None, "agent", "ok"),
    ("approval_requested", "create_ticket", "agent", "pending"),
    ("run_paused", None, "system", "pending"),
    ("approval_resolved", "create_ticket", "ops-lead", "ok"),
    ("tool_call", "create_ticket", "agent", "ok"),
    ("tool_result", "create_ticket", "agent", "ok"),
    ("llm_final", None, "agent", "ok"),
    ("run_completed", None, "system", "ok"),
]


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


async def _verify(client, run_id: str) -> dict:
    resp = await client.get(f"/agent/runs/{run_id}/audit/verify")
    assert resp.status_code == 200
    return resp.json()


def _shape(events):
    return [(e["event_type"], e["tool_name"], e["actor"], e["outcome"]) for e in events]


# ---- Expected sequences ------------------------------------------------------------
async def test_completed_run_has_the_expected_attributed_sequence(client):
    run_id = (await client.post("/agent/runs", json=_request(LOW, f"sr-{uuid.uuid4()}"))).json()["run_id"]
    events = await _events(client, run_id)
    assert _shape(events) == LOW_VALUE_SEQUENCE
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert {e["trace_id"] for e in events} == {uuid.UUID(run_id).hex}
    verdict = await _verify(client, run_id)
    assert verdict["valid"] is True and verdict["events"] == len(LOW_VALUE_SEQUENCE)
    assert verdict["head"] == events[-1]["hash"]


async def test_approved_run_records_who_approved(client):
    run_id = (await client.post("/agent/runs", json=_request(HIGH, f"sr-{uuid.uuid4()}"))).json()["run_id"]
    await client.post(f"/agent/runs/{run_id}/approve", json={"approved": True}, headers=APPROVER)
    assert _shape(await _events(client, run_id)) == APPROVED_SEQUENCE
    assert (await _verify(client, run_id))["valid"] is True


async def test_tool_and_llm_events_carry_durations(client):
    run_id = (await client.post("/agent/runs", json=_request(LOW, f"sr-{uuid.uuid4()}"))).json()["run_id"]
    events = await _events(client, run_id)
    timed = [e for e in events if e["event_type"] in ("tool_result", "llm_decision", "llm_final")]
    assert timed and all(isinstance(e["data"]["duration_ms"], int) and e["data"]["duration_ms"] >= 0 for e in timed)


async def test_recovered_run_keeps_one_valid_chain(service, monkeypatch):
    monkeypatch.setattr(settings, "run_lease_seconds", 0)
    client = service.client
    ext = f"sr-{uuid.uuid4()}"
    faults.arm("after_read_tool")
    with pytest.raises(BaseException):
        await client.post("/agent/runs", json=_request(LOW, ext))
    await service.restart()
    from .helpers import run_id_for

    run_id = await run_id_for(ext)
    outcomes = await recovery.recover_orphans(service.graph)
    assert run_id in {o["run_id"] for o in outcomes}
    events = await _events(service.client, run_id)
    recovered = [e for e in events if e["event_type"] == "run_recovered"]
    assert recovered and recovered[0]["actor"] == "system:recovery"
    assert (await _verify(service.client, run_id))["valid"] is True


# ---- Tamper evidence -----------------------------------------------------------------
async def _completed_run(client) -> str:
    return (await client.post("/agent/runs", json=_request(LOW, f"sr-{uuid.uuid4()}"))).json()["run_id"]


async def _sql(statement: str, **params) -> None:
    async with async_session() as s:
        await s.execute(text(statement), params)
        await s.commit()


async def test_edited_row_breaks_the_chain(client):
    run_id = await _completed_run(client)
    await _sql(
        "UPDATE audit_events SET data = '{\"output\": {\"ticket_id\": \"forged\"}}' "
        "WHERE run_id = CAST(:rid AS uuid) AND seq = 10",
        rid=run_id,
    )
    verdict = await _verify(client, run_id)
    assert verdict["valid"] is False
    assert {"seq": 10, "problem": "row content does not match its hash"} in verdict["problems"]


async def test_changed_actor_breaks_the_chain(client):
    run_id = await _completed_run(client)
    await _sql("UPDATE audit_events SET actor = 'someone-else' WHERE run_id = CAST(:rid AS uuid) AND seq = 1", rid=run_id)
    assert (await _verify(client, run_id))["valid"] is False


async def test_deleted_middle_row_breaks_the_chain(client):
    run_id = await _completed_run(client)
    await _sql("DELETE FROM audit_events WHERE run_id = CAST(:rid AS uuid) AND seq = 5", rid=run_id)
    verdict = await _verify(client, run_id)
    assert verdict["valid"] is False
    assert any("prev_hash" in p["problem"] for p in verdict["problems"])


async def test_removed_last_rows_are_detected(client):
    run_id = await _completed_run(client)
    await _sql("DELETE FROM audit_events WHERE run_id = CAST(:rid AS uuid) AND seq >= 11", rid=run_id)
    verdict = await _verify(client, run_id)
    assert verdict["valid"] is False
    assert any("chain head" in p["problem"] for p in verdict["problems"])


async def test_concurrent_writers_keep_the_chain_intact(client):
    run_id = await _completed_run(client)
    set_run_id(run_id)
    await asyncio.gather(*[audit.record("note", data={"i": i}) for i in range(20)])
    events = await _events(client, run_id)
    assert [e["seq"] for e in events] == list(range(1, len(LOW_VALUE_SEQUENCE) + 21))
    assert (await _verify(client, run_id))["valid"] is True


async def test_verify_unknown_run_is_404(client):
    assert (await client.get(f"/agent/runs/{uuid.uuid4()}/audit/verify")).status_code == 404


# ---- Tracing -----------------------------------------------------------------------
def test_tracing_is_off_without_keys(monkeypatch):
    monkeypatch.setattr(settings, "langfuse_public_key", None)
    assert tracing.callbacks_for(str(uuid.uuid4())) == []
    base = {"configurable": {"thread_id": "x"}}
    assert tracing.run_config("x", base) is base


@pytest.fixture
def langfuse_in_memory(monkeypatch):
    """Langfuse enabled, exporting spans to memory instead of the network."""
    pytest.importorskip("langfuse")
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    monkeypatch.setattr(settings, "langfuse_public_key", f"pk-lf-test-{uuid.uuid4().hex[:8]}")
    monkeypatch.setattr(settings, "langfuse_secret_key", "sk-lf-test")
    monkeypatch.setattr(settings, "langfuse_host", "http://127.0.0.1:9")
    exporter = InMemorySpanExporter()
    client = tracing.init(span_exporter=exporter)
    yield client, exporter
    tracing.shutdown()


def test_langfuse_trace_id_is_the_run_trace_id(langfuse_in_memory):
    run_id = str(uuid.uuid4())
    config = tracing.run_config(run_id, {"configurable": {"thread_id": run_id}})
    handler = config["callbacks"][0]
    assert handler._trace_context["trace_id"] == audit.trace_id_for(run_id) == uuid.UUID(run_id).hex
    assert config["metadata"]["run_id"] == run_id


async def test_run_spans_land_in_the_runs_trace(client, langfuse_in_memory):
    """End to end: every span a real run emits (graph nodes, LLM calls) carries
    the trace id stamped on the run's audit rows, across the approval pause."""
    langfuse, exporter = langfuse_in_memory
    run_id = (await client.post("/agent/runs", json=_request(HIGH, f"sr-{uuid.uuid4()}"))).json()["run_id"]
    await client.post(f"/agent/runs/{run_id}/approve", json={"approved": True}, headers=APPROVER)
    langfuse.flush()
    spans = exporter.get_finished_spans()
    assert len(spans) >= 5
    assert {format(sp.context.trace_id, "032x") for sp in spans} == {uuid.UUID(run_id).hex}
    names = {sp.name for sp in spans}
    assert {"agent", "approval"} <= names
    assert {e["trace_id"] for e in await _events(client, run_id)} == {uuid.UUID(run_id).hex}
