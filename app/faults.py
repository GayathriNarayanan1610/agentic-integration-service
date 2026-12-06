"""Crash-point fault injection for recovery testing.

`maybe_crash("after_ticket_insert")` raises `SimulatedCrash` once if that point
is armed. `SimulatedCrash` derives from BaseException on purpose: it must not
be swallowed by the ordinary `except Exception` error handling in tools and
nodes, exactly like a real process kill. LangGraph therefore never commits the
interrupted step's checkpoint, which is the window recovery has to cover:
the side effect happened, the checkpoint did not.

Points are disarmed when they fire, so the recovery path runs clean.
Never armed in production unless ALLOW_FAULT_INJECTION=true.
"""
from __future__ import annotations

from .config import settings

CRASH_POINTS = (
    "after_run_registered",       # run row written, graph not started
    "after_read_tool",            # a read tool returned, step not checkpointed
    "after_approval_requested",   # approval row written, interrupt not reached
    "after_approval_decision",    # human decided, ticket not yet written
    "after_ticket_insert",        # ticket committed, step not checkpointed
    "before_final_status",        # graph finished, run status not yet updated
)

_armed: set[str] = set()


class SimulatedCrash(BaseException):
    """Stands in for the process dying at a precise point."""


def arm(point: str) -> None:
    if point not in CRASH_POINTS:
        raise ValueError(f"unknown crash point {point!r}")
    _armed.add(point)


def disarm_all() -> None:
    _armed.clear()


def maybe_crash(point: str) -> None:
    if point in _armed:
        _armed.discard(point)
        raise SimulatedCrash(point)


def arm_from_settings() -> None:
    if not settings.allow_fault_injection:
        return
    for point in filter(None, (p.strip() for p in settings.fault_inject.split(","))):
        arm(point)
