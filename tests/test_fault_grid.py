"""Fault x step grid: every step of a run (the LLM and each tool) is hit by
every kind of fault, and each case must end in its expected state.

    faults: transient error  - one transport failure, absorbed by a retry
            transient timeout- one hung call, cut off by the timeout, retried
            persistent error - the dependency is down for every retry
            persistent timeout - the dependency hangs on every retry
            crash            - the process dies mid-call; restart + recovery

Expected outcomes:
  * a transient fault never changes the result: completed, exactly 1 ticket
  * a crash is recovered: completed, exactly 1 ticket (never 2)
  * a tool that stays down ends the run cleanly with no ticket; the agent does
    not act on missing data
  * a model that stays down fails the run with a stable error_code

Results print as a table at the end of the run (and go to the CI summary).
"""
from __future__ import annotations

import pytest

from app import faults, recovery
from app.config import settings

from .conftest import GRID_RESULTS
from .helpers import LOW, events, request, run_id_for, shrink_tool_timeouts, tickets_for_request

STEPS = ("llm", "tool:lookup_customer", "tool:enrich_company", "tool:create_ticket")
FAULTS = {
    # name: (kind, times)
    "transient_error": ("error", 1),
    "transient_timeout": ("timeout", 1),
    "persistent_error": ("error", None),
    "persistent_timeout": ("timeout", None),
    "crash": ("crash", 1),
}


def expected(step: str, fault: str) -> tuple[str, int, str | None]:
    """(final status, tickets, error_code) a case must end with."""
    if fault.startswith("transient") or fault == "crash":
        return "completed", 1, None
    if step == "llm":
        return "failed", 0, "llm_timeout" if fault == "persistent_timeout" else "llm_unavailable"
    return "completed", 0, None


def _is_crash(exc: BaseException) -> bool:
    if isinstance(exc, faults.SimulatedCrash):
        return True
    return isinstance(exc, BaseExceptionGroup) and any(_is_crash(e) for e in exc.exceptions)


CASES = [(step, fault) for step in STEPS for fault in FAULTS]


@pytest.mark.parametrize("step, fault", CASES, ids=[f"{s.removeprefix('tool:')}-{f}" for s, f in CASES])
async def test_fault_grid(service, monkeypatch, step, fault):
    shrink_tool_timeouts(monkeypatch, 0.2)
    monkeypatch.setattr(settings, "llm_timeout_seconds", 0.2)
    monkeypatch.setattr(settings, "run_lease_seconds", 0)
    body = request(LOW)
    ext = body["support_request"]["external_id"]
    kind, times = FAULTS[fault]
    faults.inject(step, kind, times)

    status = error_code = None
    try:
        resp = (await service.client.post("/agent/runs", json=body)).json()
        run_id, status, error_code = resp["run_id"], resp["status"], resp.get("error_code")
    except BaseException as exc:  # noqa: BLE001
        if not _is_crash(exc):
            raise
        # The process died mid-call: come back and let recovery finish the run.
        faults.disarm_all()
        await service.restart()
        run_id = await run_id_for(ext)
        outcomes = await recovery.recover_orphans(service.graph)
        assert run_id in {o["run_id"] for o in outcomes}, outcomes
        final = (await service.client.get(f"/agent/runs/{run_id}")).json()
        status, error_code = final["status"], final.get("error_code")
    finally:
        faults.disarm_all()

    want_status, want_tickets, want_code = expected(step, fault)
    got_tickets = await tickets_for_request(ext)
    verdict = (await service.client.get(f"/agent/runs/{run_id}/audit/verify")).json()
    passed = (
        status == want_status
        and got_tickets == want_tickets
        and error_code == want_code
        and verdict["valid"]
    )
    GRID_RESULTS.append(
        {
            "step": step.removeprefix("tool:"),
            "fault": fault,
            "expected": f"{want_status}/{want_tickets}" + (f"/{want_code}" if want_code else ""),
            "observed": f"{status}/{got_tickets}" + (f"/{error_code}" if error_code else ""),
            "tickets": got_tickets,
            "passed": passed,
        }
    )
    assert passed, {
        "status": status, "tickets": got_tickets, "error_code": error_code,
        "chain_valid": verdict["valid"], "events": [e["event_type"] for e in await events(service.client, run_id)],
    }
