"""Fault injection for recovery and failure-scenario testing.

Two kinds of injection point:

* Crash points (`maybe_crash("after_ticket_insert")`) at precise places in the
  run's lifecycle. They raise `SimulatedCrash` once.
* Step faults (`await apply("tool:enrich_company")`, `await apply("llm")`) at
  the start of each tool or LLM call. A step fault is one of:
      crash    - SimulatedCrash, like a process kill mid-call
      error    - a transient-looking transport error (httpx.ConnectError)
      timeout  - the call hangs until the caller's timeout cancels it
  and fires `times` times (None = every call), so a test can model both a
  blip that a retry absorbs and an outage that outlasts every retry.

`SimulatedCrash` derives from BaseException on purpose: it must not be
swallowed by the ordinary `except Exception` error handling in tools and
nodes, exactly like a real process kill. LangGraph therefore never commits the
interrupted step's checkpoint, which is the window recovery has to cover:
the side effect happened, the checkpoint did not.

Never armed in production unless ALLOW_FAULT_INJECTION=true.
FAULT_INJECT takes comma-separated tokens: a crash point name
(`after_ticket_insert`) or `kind@target[*times]` (`error@tool:crm*2`).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

import httpx

from .config import settings

CRASH_POINTS = (
    "after_run_registered",       # run row written, graph not started
    "after_read_tool",            # a read tool returned, step not checkpointed
    "after_approval_requested",   # approval row written, interrupt not reached
    "after_approval_decision",    # human decided, ticket not yet written
    "after_ticket_insert",        # ticket committed, step not checkpointed
    "before_final_status",        # graph finished, run status not yet updated
)

FAULT_KINDS = ("crash", "error", "timeout")

_armed: set[str] = set()


@dataclass
class _StepFault:
    kind: str
    remaining: int | None  # None = fire on every call


_step_faults: dict[str, _StepFault] = {}


class SimulatedCrash(BaseException):
    """Stands in for the process dying at a precise point."""


class InjectedError(httpx.ConnectError):
    """A transport failure that a real network could have produced."""


def arm(point: str) -> None:
    if point not in CRASH_POINTS:
        raise ValueError(f"unknown crash point {point!r}")
    _armed.add(point)


def inject(target: str, kind: str, times: int | None = 1) -> None:
    """Make the next `times` calls at `target` ("llm", "tool:<name>") fail."""
    if kind not in FAULT_KINDS:
        raise ValueError(f"unknown fault kind {kind!r}")
    if not (target == "llm" or target.startswith("tool:")):
        raise ValueError(f"unknown fault target {target!r}")
    _step_faults[target] = _StepFault(kind, times)


def disarm_all() -> None:
    _armed.clear()
    _step_faults.clear()


def maybe_crash(point: str) -> None:
    if point in _armed:
        _armed.discard(point)
        raise SimulatedCrash(point)


async def apply(target: str) -> None:
    """Fire the step fault armed for `target`, if any."""
    fault = _step_faults.get(target)
    if fault is None:
        return
    if fault.remaining is not None:
        fault.remaining -= 1
        if fault.remaining <= 0:
            del _step_faults[target]
    if fault.kind == "crash":
        raise SimulatedCrash(target)
    if fault.kind == "error":
        raise InjectedError(f"injected transport error at {target}")
    await asyncio.sleep(3600)  # "timeout": hang until the caller gives up


def arm_from_settings() -> None:
    if not settings.allow_fault_injection:
        return
    for token in filter(None, (t.strip() for t in settings.fault_inject.split(","))):
        if "@" not in token:
            arm(token)
            continue
        kind, _, target = token.partition("@")
        times: int | None = 1
        if "*" in target:
            target, _, n = target.partition("*")
            times = None if n == "inf" else int(n)
        inject(target, kind, times)
