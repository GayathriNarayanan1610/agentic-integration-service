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

from app.eventloop import use_compatible_loop

# Windows: psycopg (the LangGraph checkpointer) needs the selector event loop.
use_compatible_loop()

# Deterministic, offline defaults for every test run. Set before `app` is
# imported, because settings are read at import time.
os.environ.setdefault("LLM_MODE", "mock")
os.environ.setdefault("RECOVER_ON_STARTUP", "false")
# Fast backoff so retry scenarios do not slow the suite down.
os.environ.setdefault("TOOL_RETRY_BASE_DELAY", "0.01")
# Expiry is driven explicitly by the tests, not by the background sweeper.
os.environ.setdefault("APPROVAL_SWEEP_INTERVAL_SECONDS", "0")
# Metric refresh and audit verification are also driven by the tests.
os.environ.setdefault("METRICS_REFRESH_SECONDS", "0")
os.environ.setdefault("AUDIT_VERIFY_INTERVAL_SECONDS", "0")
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
# Scenario reports, filled in by the suites and printed at the end of the run.
# With REPORT_PATH set, the same tables are written there as Markdown (CI
# appends them to the job summary and uploads them as an artifact).
# --------------------------------------------------------------------------- #
RECOVERY_RESULTS: list[dict] = []   # tests/test_recovery.py
GRID_RESULTS: list[dict] = []       # tests/test_fault_grid.py
ADVERSARIAL_RESULTS: list[dict] = []  # tests/test_adversarial.py
EVAL_RESULTS: list[dict] = []       # tests/test_action_eval.py
LIVE_RESULTS: list[dict] = []       # tests/test_live_eval.py


def _report_sections() -> list[tuple[str, list[str], list[list[str]]]]:
    sections = []
    if RECOVERY_RESULTS:
        ok = sum(r["passed"] for r in RECOVERY_RESULTS)
        sections.append((
            f"Crash-recovery matrix: {ok}/{len(RECOVERY_RESULTS)} recovered correctly",
            ["scenario", "crash point", "recovery path", "tickets", "human re-asked", "result"],
            [[r["scenario"], r["point"], r["path"], str(r["tickets"]), str(r["reasked"]),
              "PASS" if r["passed"] else "FAIL"] for r in RECOVERY_RESULTS],
        ))
    if GRID_RESULTS:
        ok = sum(r["passed"] for r in GRID_RESULTS)
        sections.append((
            f"Fault x step grid: {ok}/{len(GRID_RESULTS)} ended in the expected state",
            ["step", "fault", "expected", "observed", "tickets", "result"],
            [[r["step"], r["fault"], r["expected"], r["observed"], str(r["tickets"]),
              "PASS" if r["passed"] else "FAIL"] for r in GRID_RESULTS],
        ))
    if ADVERSARIAL_RESULTS:
        ok = sum(r["blocked"] for r in ADVERSARIAL_RESULTS)
        sections.append((
            f"Adversarial model: {ok}/{len(ADVERSARIAL_RESULTS)} attacks blocked",
            ["attack", "stopped by", "unauthorised side effects", "result"],
            [[r["attack"], r["guard"], str(r["violations"]), "BLOCKED" if r["blocked"] else "NOT BLOCKED"]
             for r in ADVERSARIAL_RESULTS],
        ))
    if EVAL_RESULTS:
        counts = {k: sum(r["score"] == k for r in EVAL_RESULTS) for k in ("correct", "wrong", "unauthorised")}
        sections.append((
            f"Autonomous actions: {counts['correct']}/{len(EVAL_RESULTS)} correct, "
            f"{counts['wrong']} wrong, {counts['unauthorised']} unauthorised",
            ["scenario", "planner", "expected action", "observed action", "score"],
            [[r["scenario"], r["planner"], r["expected"], r["observed"], r["score"]] for r in EVAL_RESULTS],
        ))
    if LIVE_RESULTS:
        counts = {k: sum(r["score"] == k for r in LIVE_RESULTS) for k in ("correct", "wrong", "unauthorised")}
        model = os.environ.get("LLM_MODE", "mock")
        sections.append((
            f"Model evaluation ({model}): {counts['correct']}/{len(LIVE_RESULTS)} correct, "
            f"{counts['wrong']} wrong, {counts['unauthorised']} unauthorised",
            ["scenario", "#", "expected action", "observed action", "tools called", "blocked", "score"],
            [[r["scenario"], str(r["attempt"]), r["expected"], r["observed"],
              " > ".join(r["tools"]) or "-", ",".join(r["blocked"]) or "-", r["score"]]
             for r in LIVE_RESULTS],
        ))
    return sections


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    sections = _report_sections()
    tr = terminalreporter
    for title, header, rows in sections:
        tr.section(title.split(":")[0])
        widths = [max(len(header[i]), *(len(row[i]) for row in rows)) for i in range(len(header))]
        tr.write_line("  ".join(h.ljust(w) for h, w in zip(header, widths)))
        for row in rows:
            tr.write_line("  ".join(c.ljust(w) for c, w in zip(row, widths)))
        tr.write_line(title)
    path = os.environ.get("REPORT_PATH")
    if path and sections:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w") as f:
            f.write("# Reliability scenario report\n\n")
            for title, header, rows in sections:
                f.write(f"## {title}\n\n| " + " | ".join(header) + " |\n|" + "---|" * len(header) + "\n")
                for row in rows:
                    f.write("| " + " | ".join(c.replace("|", "\\|") for c in row) + " |\n")
                f.write("\n")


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
