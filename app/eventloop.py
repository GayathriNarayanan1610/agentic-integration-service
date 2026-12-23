"""Event loop compatibility for Windows.

Python's default loop on Windows (ProactorEventLoop) does not support the
socket calls psycopg's async mode needs, and the LangGraph checkpointer uses
psycopg. On that loop every pool connection fails and startup times out after
30 s with nothing but repeated warnings. This module selects the compatible
loop before one is created, and turns a wrong loop into an immediate,
explained error.
"""
from __future__ import annotations

import asyncio
import sys


def use_compatible_loop() -> None:
    """Call before any event loop is created (launcher, test setup)."""
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # type: ignore[attr-defined]


def check_running_loop(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Fail fast, with the fix in the message, on an unsupported loop."""
    loop = loop or asyncio.get_running_loop()
    if type(loop).__name__ == "ProactorEventLoop":
        raise RuntimeError(
            "This event loop (ProactorEventLoop, the Windows default) cannot run psycopg in "
            "async mode, which the LangGraph checkpointer needs. Start the service with "
            "`python -m app --port 8000` instead of `uvicorn app.main:app`, or add `--reload` "
            "to the uvicorn command."
        )
