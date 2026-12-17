"""Metrics, continuous audit verification and the alert rules that use them."""
from __future__ import annotations

import re
import uuid
from pathlib import Path

import pytest
import yaml
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import text

from app import faults, metrics
from app.config import settings
from app.db import async_session

from .conftest import APPROVER, VIEWER
from .helpers import HIGH, LOW, request, shrink_tool_timeouts

ALERTS = Path(__file__).resolve().parent.parent / "ops" / "prometheus" / "alerts.yml"


async def _scrape(client) -> dict[tuple[str, tuple], float]:
    resp = await client.get("/metrics")
    assert resp.status_code == 200
    out = {}
    for family in text_string_to_metric_families(resp.text):
        for sample in family.samples:
            out[(sample.name, tuple(sorted(sample.labels.items())))] = sample.value
    return out


def _value(samples, name, **labels) -> float:
    return samples.get((name, tuple(sorted(labels.items()))), 0.0)


async def _delta(client, run, name, **labels) -> float:
    before = _value(await _scrape(client), name, **labels)
    await run()
    return _value(await _scrape(client), name, **labels) - before


# ---- Event counters -----------------------------------------------------------------
async def test_completed_run_is_counted(client):
    async def run():
        await client.post("/agent/runs", json=request(LOW))

    assert await _delta(client, run, "agent_runs_finished_total", status="completed", error_code="") == 1
    samples = await _scrape(client)
    assert _value(samples, "agent_tool_calls_total", tool="create_ticket", outcome="ok", error_code="") >= 1
    assert _value(samples, "agent_tool_call_duration_seconds_count", tool="enrich_company") >= 1
    assert _value(samples, "agent_llm_call_duration_seconds_count") >= 3


async def test_failed_run_is_counted_with_its_error_code(client, monkeypatch):
    monkeypatch.setattr(settings, "llm_timeout_seconds", 0.05)

    async def run():
        faults.inject("llm", "timeout", times=None)
        try:
            await client.post("/agent/runs", json=request(LOW))
        finally:
            faults.disarm_all()

    assert await _delta(client, run, "agent_runs_finished_total", status="failed", error_code="llm_timeout") == 1


async def test_retries_and_refusals_are_counted(client, monkeypatch):
    shrink_tool_timeouts(monkeypatch, 0.2)

    async def blip():
        faults.inject("tool:enrich_company", "timeout", times=1)
        try:
            await client.post("/agent/runs", json=request(LOW))
        finally:
            faults.disarm_all()

    assert await _delta(client, blip, "agent_tool_retries_total", tool="enrich_company", error_code="timeout") == 1

    async def viewer():
        await client.post("/agent/runs", json=request(LOW), headers=VIEWER)

    assert await _delta(client, viewer, "agent_permission_denied_total", tool="create_ticket") == 1


async def test_approval_decisions_are_counted(client):
    async def approve():
        run_id = (await client.post("/agent/runs", json=request(HIGH))).json()["run_id"]
        await client.post(f"/agent/runs/{run_id}/approve", json={"approved": True}, headers=APPROVER)

    assert await _delta(client, approve, "agent_approval_decisions_total", decision="approved") == 1


# ---- State gauges ---------------------------------------------------------------------
async def test_state_gauges_reflect_the_database(client):
    await client.post("/agent/runs", json=request(HIGH))  # leaves one pending approval
    await metrics.refresh_state()
    samples = await _scrape(client)
    async with async_session() as s:
        pending = (await s.execute(text("SELECT count(*) FROM approval_requests WHERE status='pending'"))).scalar_one()
        waiting = (await s.execute(text("SELECT count(*) FROM agent_runs WHERE status='awaiting_approval'"))).scalar_one()
    assert _value(samples, "agent_approvals_pending") == pending >= 1
    assert _value(samples, "agent_runs", status="awaiting_approval") == waiting
    assert _value(samples, "agent_approval_oldest_pending_seconds") >= 0


# ---- Continuous audit verification --------------------------------------------------
async def test_verifier_flags_a_tampered_chain_until_it_is_fixed(client):
    run_id = (await client.post("/agent/runs", json=request(LOW))).json()["run_id"]
    async with async_session() as s:
        original = (await s.execute(
            text("SELECT data FROM audit_events WHERE run_id = CAST(:r AS uuid) AND seq = 3"), {"r": run_id}
        )).scalar_one()
        await s.execute(
            text("UPDATE audit_events SET data = '{\"input\": {}}' WHERE run_id = CAST(:r AS uuid) AND seq = 3"),
            {"r": run_id},
        )
        await s.commit()

    broken = await metrics.verify_recent_audits()
    assert run_id in {b["run_id"] for b in broken}
    samples = await _scrape(client)
    assert _value(samples, "agent_audit_chain_broken_runs") >= 1
    assert _value(samples, "agent_audit_chain_verifications_total", result="broken") >= 1

    # Restoring the row clears the alert on the next pass.
    async with async_session() as s:
        await s.execute(
            text("UPDATE audit_events SET data = CAST(:d AS jsonb) WHERE run_id = CAST(:r AS uuid) AND seq = 3"),
            {"r": run_id, "d": __import__("json").dumps(original)},
        )
        await s.commit()
    assert run_id not in {b["run_id"] for b in await metrics.verify_recent_audits()}
    assert run_id not in metrics._broken


async def test_background_jobs_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(settings, "metrics_refresh_seconds", 0)
    monkeypatch.setattr(settings, "audit_verify_interval_seconds", 0)
    assert metrics.background_jobs() == []


# ---- Endpoint protection ------------------------------------------------------------
async def test_metrics_token(client, monkeypatch):
    monkeypatch.setattr(settings, "metrics_token", "scrape-secret")
    assert (await client.get("/metrics")).status_code == 401
    assert (await client.get("/metrics", headers={"Authorization": "Bearer nope"})).status_code == 401
    assert (await client.get("/metrics", headers={"Authorization": "Bearer scrape-secret"})).status_code == 200


# ---- Alert rules ----------------------------------------------------------------------
def _exported_names() -> set[str]:
    names = set()
    for family in metrics.REGISTRY.collect():
        for sample in family.samples:
            names.add(sample.name)
        names.add(family.name)
    return names


def _rules():
    return yaml.safe_load(ALERTS.read_text())["groups"][0]["rules"]


@pytest.mark.parametrize("rule", _rules(), ids=lambda r: r["alert"])
def test_alert_rules_only_use_exported_metrics(rule):
    used = set(re.findall(r"\b(agent_[a-z_]+)\b", rule["expr"]))
    assert used, "rule uses no service metric"
    missing = used - _exported_names()
    # Histogram/counter sample names only appear once observed; check their family.
    missing = {m for m in missing if re.sub(r"_(bucket|count|sum|total)$", "", m) not in _exported_names()}
    assert not missing, missing


@pytest.mark.parametrize("rule", _rules(), ids=lambda r: r["alert"])
def test_alert_rules_are_actionable(rule):
    assert rule["labels"]["severity"] in {"page", "ticket"}
    assert rule["annotations"]["summary"]
