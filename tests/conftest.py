"""Shared test setup.

Database: uses DATABASE_URL if set; otherwise boots a throwaway Postgres via
`pgserver` if installed; otherwise DB-backed tests skip themselves.

The `service` fixture runs the real FastAPI lifespan (connection pool,
AsyncPostgresSaver checkpointer, compiled graph) and can *restart* it, which
is how the recovery tests simulate a process dying and coming back.
"""
from __future__ import annotations

import contextlib
import os

import pytest

# Deterministic, offline defaults for every test run. Set before `app` is
# imported, because settings are read at import time.
os.environ.setdefault("LLM_MODE", "mock")
os.environ.setdefault("RECOVER_ON_STARTUP", "false")
# Fast backoff so retry scenarios do not slow the suite down.
os.environ.setdefault("TOOL_RETRY_BASE_DELAY", "0.01")
# Expiry is driven explicitly by the tests, not by the background sweeper.
os.environ.setdefault("APPROVAL_SWEEP_INTERVAL_SECONDS", "0")
# One API key per role. The default test client acts as the requester.
os.environ.setdefault(
    "API_KEYS",
    "test-requester-key=intake-service:requester,"
    "test-approver-key=ops-lead:approver,"
    "test-approver2-key=duty-manager:approver,"
    "test-viewer-key=auditor:viewer,"
    "test-admin-key=platform-admin:admin",
)

REQUESTER = {"X-API-Key": "test-requester-key"}
APPROVER = {"X-API-Key": "test-approver-key"}
VIEWER = {"X-API-Key": "test-viewer-key"}
ADMIN = {"X-API-Key": "test-admin-key"}

_server = None


def pytest_configure(config):
    global _server
    if os.environ.get("DATABASE_URL"):
        return
    try:
        import pgserver
    except Exception:
        return
    try:
        _server = pgserver.get_server("/tmp/pgdata_test")
        try:
            _server.psql("CREATE DATABASE agentic;")
        except Exception:
            pass  # already exists
        uri = _server.get_uri(database="agentic").replace("postgresql://", "postgresql+asyncpg://")
        os.environ["DATABASE_URL"] = uri
    except Exception:
        _server = None


def pytest_unconfigure(config):
    global _server
    if _server is not None:
        try:
            _server.cleanup()
        except Exception:
            pass
        _server = None


# --------------------------------------------------------------------------- #
# Recovery matrix summary (filled in by tests/test_recovery.py)
# --------------------------------------------------------------------------- #
RECOVERY_RESULTS: list[dict] = []


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    if not RECOVERY_RESULTS:
        return
    tr = terminalreporter
    tr.section("crash-recovery matrix")
    ok = sum(1 for r in RECOVERY_RESULTS if r["passed"])
    for r in RECOVERY_RESULTS:
        mark = "PASS" if r["passed"] else "FAIL"
        tr.write_line(
            f"{mark}  {r['scenario']:<17} crash={r['point']:<25} "
            f"path={r['path']:<22} tickets={r['tickets']} re-asked={r['reasked']}"
        )
    tr.write_line(f"recovered correctly: {ok}/{len(RECOVERY_RESULTS)}")


# --------------------------------------------------------------------------- #
# Service harness
# --------------------------------------------------------------------------- #
class Service:
    """The app with its lifespan running, plus an HTTP client and restart()."""

    def __init__(self, app):
        self.app = app
        self._stack: contextlib.AsyncExitStack | None = None
        self.client = None

    @property
    def graph(self):
        return self.app.state.graph

    async def start(self):
        import httpx
        from httpx import ASGITransport

        self._stack = contextlib.AsyncExitStack()
        await self._stack.enter_async_context(self.app.router.lifespan_context(self.app))
        self.client = await self._stack.enter_async_context(
            httpx.AsyncClient(
                transport=ASGITransport(app=self.app), base_url="http://test", headers=REQUESTER
            )
        )

    async def stop(self):
        if self._stack is not None:
            await self._stack.aclose()
            self._stack = None

    async def restart(self):
        """Tear down pool, checkpointer and graph, then build them again."""
        from app.db import engine

        await self.stop()
        await engine.dispose()
        await self.start()


async def _db_available() -> bool:
    from sqlalchemy import text

    from app.db import async_session

    try:
        async with async_session() as session:
            await session.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


@pytest.fixture
async def service():
    from app import faults
    from app.db import engine
    from app.main import app

    # pytest-asyncio gives each test its own event loop; drop pooled
    # connections bound to a previous loop.
    await engine.dispose()
    if not await _db_available():
        pytest.skip("Postgres not available (set DATABASE_URL / run under docker compose)")
    faults.disarm_all()
    svc = Service(app)
    await svc.start()
    try:
        yield svc
    finally:
        faults.disarm_all()
        await svc.stop()
        await engine.dispose()


@pytest.fixture
async def client(service):
    return service.client
