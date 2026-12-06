"""Crash-recovery matrix.

Each case kills the run at one precise point (a SimulatedCrash, which nothing
in the app catches — like a process kill), then *restarts the service*
(new connection pool, new checkpointer, new compiled graph) and runs crash
recovery. It then checks the invariants that matter for an agent taking real
actions:

  * the run ends in the right state (completed)
  * exactly one ticket exists for the source request (zero if rejected)
  * exactly one approval request and one approval decision were recorded
  * the recovery path taken is recorded in the audit trail

The results print as a table at the end of the pytest run.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select

from app import faults, recovery
from app.config import settings
from app.db import async_session
from app.idempotency import action_key
from app.models import ApprovalRequest
from app.services import tickets

from .conftest import APPROVER, RECOVERY_RESULTS

LOW, HIGH = "C-2002", "C-1001"  # globex.com (auto-create), acme.io (needs approval)

# (scenario, customer, crash point, approve?, expected tickets)
CASES = [
    ("low_value", LOW, "after_run_registered", None, 1),
    ("low_value", LOW, "after_read_tool", None, 1),
    ("low_value", LOW, "after_ticket_insert", None, 1),
    ("low_value", LOW, "before_final_status", None, 1),
    ("high_approved", HIGH, "after_run_registered", True, 1),
    ("high_approved", HIGH, "after_read_tool", True, 1),
    ("high_approved", HIGH, "after_approval_requested", True, 1),
    ("high_approved", HIGH, "after_approval_decision", True, 1),
    ("high_approved", HIGH, "after_ticket_insert", True, 1),
    ("high_approved", HIGH, "before_final_status", True, 1),
    ("high_rejected", HIGH, "after_approval_decision", False, 0),
    ("high_rejected", HIGH, "before_final_status", False, 0),
]

# Points reached while the human decision is being applied (inside /approve).
_DURING_APPROVE = {"after_approval_decision", "after_ticket_insert", "before_final_status"}


def _request(customer_id: str, external_id: str) -> dict:
    return {
        "support_request": {
            "external_id": external_id,
            "customer_id": customer_id,
            "subject": "Cannot log in",
            "message": "User reports repeated 500 errors on login.",
        }
    }


def _is_crash(exc: BaseException) -> bool:
    if isinstance(exc, faults.SimulatedCrash):
        return True
    return isinstance(exc, BaseExceptionGroup) and any(_is_crash(e) for e in exc.exceptions)


async def _crashing(coro):
    try:
        await coro
    except BaseException as exc:  # noqa: BLE001
        if _is_crash(exc):
            return
        raise
    pytest.fail("expected the armed crash point to fire")


async def _run_id_for(service, external_id: str) -> str:
    from app.models import AgentRun

    async with async_session() as s:
        return str(
            (await s.execute(select(AgentRun.id).where(AgentRun.external_id == external_id))).scalar_one()
        )


async def _approval_rows(run_id: str) -> int:
    async with async_session() as s:
        return (
            await s.execute(
                select(func.count()).select_from(ApprovalRequest).where(ApprovalRequest.run_id == uuid.UUID(run_id))
            )
        ).scalar_one()


@pytest.mark.parametrize(
    "scenario, customer, point, approve, expected_tickets",
    CASES,
    ids=[f"{c[0]}-{c[2]}" for c in CASES],
)
async def test_recovers_from_crash(service, monkeypatch, scenario, customer, point, approve, expected_tickets):
    # Leases expire immediately, so the restarted service treats the crashed
    # run as orphaned (in production this is RUN_LEASE_SECONDS, default 300).
    monkeypatch.setattr(settings, "run_lease_seconds", 0)
    client = service.client
    ext = f"sr-{uuid.uuid4()}"
    decision = {"approved": approve, "approver": "ops-lead@corp", "note": "chaos test"}
    approvals_sent = 0

    # 1. Drive the run to the crash point.
    faults.arm(point)
    if point in _DURING_APPROVE and approve is not None:
        started = (await client.post("/agent/runs", json=_request(customer, ext))).json()
        assert started["status"] == "awaiting_approval"
        approvals_sent += 1
        await _crashing(client.post(f"/agent/runs/{started['run_id']}/approve", json=decision, headers=APPROVER))
    else:
        await _crashing(client.post("/agent/runs", json=_request(customer, ext)))
    run_id = await _run_id_for(service, ext)

    # 2. The process "comes back": everything in memory is rebuilt.
    await service.restart()
    outcomes = await recovery.recover_orphans(service.graph)
    mine = [o for o in outcomes if o["run_id"] == run_id]
    assert len(mine) == 1, f"run was not recovered: {outcomes}"
    path = mine[0]["path"]

    # 3. If the run is (still or again) waiting on a human, give the decision.
    status = (await service.client.get(f"/agent/runs/{run_id}")).json()
    reasked = False
    if status["status"] == "awaiting_approval":
        reasked = approvals_sent > 0
        approvals_sent += 1
        resp = await service.client.post(f"/agent/runs/{run_id}/approve", json=decision, headers=APPROVER)
        assert resp.status_code == 200, resp.text
        status = resp.json()

    # 4. Invariants.
    ticket_rows = await tickets.list_tickets_by_key(action_key("create_ticket", ext))
    events = (await service.client.get(f"/agent/runs/{run_id}/audit")).json()["events"]
    types = [e["event_type"] for e in events]

    checks = {
        "completed": status["status"] == "completed",
        "ticket_count": len(ticket_rows) == expected_tickets,
        "recovery_audited": "run_recovered" in types,
        "completed_once": types.count("run_completed") == 1,
    }
    if approve is not None:
        # Once /approve has accepted a decision, a crash must never send the
        # run back to the human.
        checks["human_not_reasked"] = not reasked
        checks["one_approval_row"] = await _approval_rows(run_id) == 1
        checks["approval_requested_once"] = types.count("approval_requested") == 1
        checks["approval_resolved_once"] = types.count("approval_resolved") == 1

    passed = all(checks.values())
    RECOVERY_RESULTS.append(
        {
            "scenario": scenario,
            "point": point,
            "path": path,
            "tickets": len(ticket_rows),
            "reasked": reasked,
            "passed": passed,
        }
    )
    assert passed, {k: v for k, v in checks.items() if not v}


async def test_recovery_ignores_runs_with_a_live_lease(service):
    """A run another instance is actively executing must not be taken over."""
    client = service.client
    ext = f"sr-{uuid.uuid4()}"
    faults.arm("after_read_tool")
    await _crashing(client.post("/agent/runs", json=_request(LOW, ext)))
    run_id = await _run_id_for(service, ext)
    # Default lease (300 s) has not expired, so recovery must leave it alone.
    outcomes = await recovery.recover_orphans(service.graph)
    assert run_id not in {o["run_id"] for o in outcomes}
