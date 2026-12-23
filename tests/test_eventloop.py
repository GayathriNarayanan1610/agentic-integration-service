"""Windows event-loop guard (app/eventloop.py), checked on any platform."""
from __future__ import annotations

import asyncio
import sys

import pytest

from app import eventloop


def test_windows_default_loop_is_refused_with_the_fix_in_the_message():
    class ProactorEventLoop(asyncio.SelectorEventLoop):  # stands in for Windows' class
        pass

    loop = ProactorEventLoop()
    try:
        with pytest.raises(RuntimeError, match="python -m app"):
            eventloop.check_running_loop(loop)
    finally:
        loop.close()


async def test_current_loop_is_accepted():
    eventloop.check_running_loop()


def test_compatible_loop_policy_on_windows(monkeypatch):
    calls = []
    monkeypatch.setattr(asyncio, "set_event_loop_policy", calls.append)
    monkeypatch.setattr(asyncio, "WindowsSelectorEventLoopPolicy", lambda: "selector", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    eventloop.use_compatible_loop()
    assert calls == ["selector"]

    calls.clear()
    monkeypatch.setattr(sys, "platform", "linux")
    eventloop.use_compatible_loop()
    assert calls == []
