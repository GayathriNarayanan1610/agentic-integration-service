"""Phase 9: schema managed by Alembic.

Each test gets its own scratch database on the same server, so it can start
from an empty or a deliberately old schema. "Matches the models" is checked
with Alembic's own autogenerate comparison: after migrating, there is nothing
left for autogenerate to do.
"""
from __future__ import annotations

import asyncio
import inspect as inspect_module
import uuid

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, make_url, text
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command
from app import db
from app.config import settings
from app.models import Base

SERVICE_TABLES = {"agent_runs", "tickets", "audit_events", "approval_requests"}

# What the tables looked like when the service first shipped (Phase 0), before
# any of the additive columns: create_all() output of the original models.
PHASE0_SCHEMA = """
CREATE TABLE agent_runs (
  id UUID PRIMARY KEY, external_id VARCHAR(200) NOT NULL, status VARCHAR(30) NOT NULL,
  request JSONB NOT NULL, lease_expires_at TIMESTAMPTZ, attempts INTEGER NOT NULL,
  last_error TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE UNIQUE INDEX ix_agent_runs_external_id ON agent_runs (external_id);
CREATE INDEX ix_agent_runs_status ON agent_runs (status);
CREATE TABLE tickets (
  id UUID PRIMARY KEY, run_id UUID, idempotency_key VARCHAR(200) NOT NULL,
  customer_id VARCHAR(100) NOT NULL, subject VARCHAR(300) NOT NULL, description TEXT NOT NULL,
  priority VARCHAR(20) NOT NULL, value FLOAT NOT NULL, status VARCHAR(20) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE UNIQUE INDEX ix_tickets_idempotency_key ON tickets (idempotency_key);
CREATE INDEX ix_tickets_run_id ON tickets (run_id);
CREATE TABLE audit_events (
  id UUID PRIMARY KEY, run_id UUID NOT NULL, ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  event_type VARCHAR(50) NOT NULL, tool_name VARCHAR(50), data JSONB NOT NULL);
CREATE INDEX ix_audit_events_run_id ON audit_events (run_id);
"""


# The project's very first version (initial commit): no agent_runs table yet,
# and approval_requests without args_hash/expires_at.
INITIAL_SCHEMA = """
CREATE TABLE tickets (
  id UUID PRIMARY KEY, run_id UUID, idempotency_key VARCHAR(200) NOT NULL,
  customer_id VARCHAR(100) NOT NULL, subject VARCHAR(300) NOT NULL, description TEXT NOT NULL,
  priority VARCHAR(20) NOT NULL, value FLOAT NOT NULL, status VARCHAR(20) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE UNIQUE INDEX ix_tickets_idempotency_key ON tickets (idempotency_key);
CREATE INDEX ix_tickets_run_id ON tickets (run_id);
CREATE TABLE audit_events (
  id UUID PRIMARY KEY, run_id UUID NOT NULL, ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  event_type VARCHAR(50) NOT NULL, tool_name VARCHAR(50), data JSONB NOT NULL);
CREATE INDEX ix_audit_events_run_id ON audit_events (run_id);
CREATE TABLE approval_requests (
  id UUID PRIMARY KEY, run_id UUID NOT NULL, tool_call_id VARCHAR(100) NOT NULL,
  tool_name VARCHAR(50) NOT NULL, proposal JSONB NOT NULL, reason VARCHAR(300) NOT NULL,
  status VARCHAR(20) NOT NULL, approver VARCHAR(120), note TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(), resolved_at TIMESTAMPTZ,
  CONSTRAINT uq_run_toolcall UNIQUE (run_id, tool_call_id));
CREATE INDEX ix_approval_requests_run_id ON approval_requests (run_id);
"""


def _url(database: str) -> str:
    return make_url(settings.database_url).set(database=database).render_as_string(
        hide_password=False
    )


@pytest.fixture
async def scratch():
    """An empty database; yields an async engine for it, drops it afterwards."""
    name = f"mig_{uuid.uuid4().hex[:12]}"
    admin = create_async_engine(settings.database_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_async_engine(_url(name))
    try:
        yield engine
    finally:
        await engine.dispose()
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


async def migrate(engine, auto: bool = True) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(db._migrate, auto)


async def state(engine) -> dict:
    def read(conn):
        ctx = MigrationContext.configure(conn, opts={"compare_type": True})
        insp = inspect(conn)
        return {
            "revision": ctx.get_current_revision(),
            "tables": set(insp.get_table_names()) - {"alembic_version"},
            "diff": compare_metadata(ctx, Base.metadata),
            "constraints": {
                c["name"] for c in insp.get_unique_constraints("audit_events")
            } if insp.has_table("audit_events") else set(),
        }

    async with engine.connect() as conn:
        return await conn.run_sync(read)


async def test_fresh_database_migrates_to_head_and_matches_models(scratch):
    await migrate(scratch)
    s = await state(scratch)
    assert s["revision"] == db.head_revision()
    assert s["tables"] == SERVICE_TABLES
    assert s["diff"] == []


async def test_migrating_twice_is_a_no_op(scratch):
    await migrate(scratch)
    await migrate(scratch)
    assert (await state(scratch))["revision"] == db.head_revision()


async def test_phase0_database_is_adopted_with_data_intact(scratch):
    async with scratch.begin() as conn:
        for statement in filter(str.strip, PHASE0_SCHEMA.split(";")):
            await conn.execute(text(statement))
        await conn.execute(text(
            "INSERT INTO agent_runs (id, external_id, status, request, attempts) "
            "VALUES (gen_random_uuid(), 'old-req-1', 'completed', '{}', 1)"
        ))
        await conn.execute(text(
            "INSERT INTO tickets (id, idempotency_key, customer_id, subject, description, "
            "priority, value, status) VALUES (gen_random_uuid(), 'k1', 'C-1', 's', 'd', "
            "'normal', 1.0, 'open')"
        ))

    await migrate(scratch)

    s = await state(scratch)
    assert s["revision"] == db.head_revision()
    assert s["tables"] == SERVICE_TABLES  # approval_requests added
    assert s["diff"] == [], s["diff"]
    # The old ALTER created a bare unique index; it is now the same constraint
    # a fresh database has.
    assert "uq_audit_run_seq" in s["constraints"]
    async with scratch.connect() as conn:
        assert (await conn.execute(text(
            "SELECT external_id, error_code FROM agent_runs"))).all() == [("old-req-1", None)]
        assert (await conn.execute(text("SELECT count(*) FROM tickets"))).scalar() == 1


async def test_initial_commit_database_without_agent_runs_is_adopted(scratch):
    """Regression: detection keyed on agent_runs, so this database looked empty
    and the baseline failed with 'relation "approval_requests" already exists'."""
    async with scratch.begin() as conn:
        for statement in filter(str.strip, INITIAL_SCHEMA.split(";")):
            await conn.execute(text(statement))
        await conn.execute(text(
            "INSERT INTO approval_requests (id, run_id, tool_call_id, tool_name, proposal, "
            "reason, status) VALUES (gen_random_uuid(), gen_random_uuid(), 't1', "
            "'create_ticket', '{}', 'high value', 'approved')"
        ))

    await migrate(scratch)

    s = await state(scratch)
    assert s["revision"] == db.head_revision()
    assert s["tables"] == SERVICE_TABLES  # agent_runs added
    assert s["diff"] == [], s["diff"]
    async with scratch.connect() as conn:
        assert (await conn.execute(text(
            "SELECT tool_call_id, status, args_hash FROM approval_requests"))).all() == [
            ("t1", "approved", None)]


async def test_database_from_the_last_pre_alembic_build_is_adopted(scratch):
    """create_all + the old ALTERs: what every database looked like before this phase."""
    async with scratch.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        for statement in db.LEGACY_MIGRATIONS:
            await conn.execute(text(statement))
    await migrate(scratch)
    s = await state(scratch)
    assert s["revision"] == db.head_revision()
    assert s["diff"] == []


async def test_without_auto_migrate_an_old_schema_refuses_to_start(scratch):
    with pytest.raises(db.SchemaOutOfDate, match="alembic upgrade head"):
        await migrate(scratch, auto=False)
    assert (await state(scratch))["tables"] == set()  # nothing touched

    await migrate(scratch)
    await migrate(scratch, auto=False)  # at head: starts fine


async def test_concurrent_startups_migrate_once(scratch):
    await asyncio.gather(*(migrate(scratch) for _ in range(4)))
    s = await state(scratch)
    assert s["revision"] == db.head_revision()
    assert s["diff"] == []


async def test_downgrade_to_base_and_back(scratch):
    def run(conn, target, down=False):
        cfg = db.alembic_config(conn)
        (command.downgrade if down else command.upgrade)(cfg, target)

    async with scratch.begin() as conn:
        await conn.run_sync(run, "head")
    async with scratch.begin() as conn:
        await conn.run_sync(run, "base", True)
    assert (await state(scratch))["tables"] == set()
    async with scratch.begin() as conn:
        await conn.run_sync(run, "head")
    assert (await state(scratch))["diff"] == []


def test_revision_history_is_linear_with_downgrades():
    script = ScriptDirectory.from_config(db.alembic_config())
    assert len(script.get_heads()) == 1
    revisions = list(script.walk_revisions())
    assert revisions[-1].revision == db.BASELINE_REVISION
    for rev in revisions:
        source = inspect_module.getsource(rev.module.downgrade)
        assert "op." in source, f"{rev.revision} has an empty downgrade()"


async def test_init_db_brings_the_service_database_to_head():
    await db.init_db()
    await db.engine.dispose()
    engine = create_async_engine(settings.database_url)
    try:
        async with engine.connect() as conn:
            current = await conn.run_sync(
                lambda c: MigrationContext.configure(c).get_current_revision()
            )
    finally:
        await engine.dispose()
    assert current == db.head_revision()
