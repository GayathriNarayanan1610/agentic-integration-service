"""Async database engine and session factory (SQLAlchemy 2.0 + asyncpg)."""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, inspect, text

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from .config import settings
from .models import Base

log = logging.getLogger(__name__)

engine = create_async_engine(settings.database_url, pool_pre_ping=True, future=True)

async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


MIGRATIONS_DIR = Path(__file__).parent / "migrations"
BASELINE_REVISION = "0001"
_LOCK_ID = 727001  # pg_advisory_xact_lock key serialising schema changes

# How a database created before Alembic was kept current: create_all() for
# new tables plus these idempotent ALTERs. They are replayed only to bring such
# a database to the baseline revision before it is stamped. New schema changes
# go in app/migrations/versions/, never here.
LEGACY_MIGRATIONS: tuple[str, ...] = (
    "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS error_code VARCHAR(50)",
    "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS deadline_at TIMESTAMPTZ",
    "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS paused_at TIMESTAMPTZ",
    "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS requested_by VARCHAR(120)",
    "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS requester_role VARCHAR(30)",
    "ALTER TABLE approval_requests ADD COLUMN IF NOT EXISTS args_hash VARCHAR(64)",
    "ALTER TABLE approval_requests ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ",
    "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS audit_head VARCHAR(64)",
    "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS audit_count INTEGER",
    "ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS seq INTEGER",
    "ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS actor VARCHAR(120)",
    "ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS outcome VARCHAR(20)",
    "ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS trace_id VARCHAR(32)",
    "ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS prev_hash VARCHAR(64)",
    "ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS hash VARCHAR(64)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_audit_run_seq ON audit_events (run_id, seq)",
)

# The ALTER above made uq_audit_run_seq a bare unique index on old databases,
# where a fresh one has a UNIQUE constraint. Same guarantee, different object:
# promote the index so every database matches the baseline exactly.
_PROMOTE_AUDIT_SEQ_INDEX = """
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uq_audit_run_seq') THEN
    ALTER TABLE audit_events ADD CONSTRAINT uq_audit_run_seq UNIQUE USING INDEX uq_audit_run_seq;
  END IF;
END $$
"""


SERVICE_TABLES = frozenset(Base.metadata.tables)


class SchemaOutOfDate(RuntimeError):
    """The database is behind the code and DB_AUTO_MIGRATE is off."""


def alembic_config(connection: Connection | None = None) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    if connection is not None:
        cfg.attributes["connection"] = connection
    return cfg


def head_revision() -> str:
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    assert head is not None
    return head


def _current_revision(connection: Connection) -> str | None:
    return MigrationContext.configure(connection).get_current_revision()


def _adopt_legacy(connection: Connection) -> None:
    """Bring a pre-Alembic database to the baseline and stamp it."""
    Base.metadata.create_all(connection)  # tables added in later phases
    for statement in LEGACY_MIGRATIONS:
        connection.execute(text(statement))
    connection.execute(text(_PROMOTE_AUDIT_SEQ_INDEX))
    command.stamp(alembic_config(connection), BASELINE_REVISION)
    log.warning("adopted pre-Alembic database: stamped at %s", BASELINE_REVISION)


def _migrate(connection: Connection, auto: bool) -> None:
    connection.execute(text(f"SELECT pg_advisory_xact_lock({_LOCK_ID})"))
    tables = set(inspect(connection).get_table_names())
    # Any service table without alembic_version is a database from before
    # Alembic. Not only agent_runs: databases from the first version of the
    # project have tickets, audit_events and approval_requests but no
    # agent_runs yet.
    legacy = "alembic_version" not in tables and bool(tables & SERVICE_TABLES)
    current = None if legacy else _current_revision(connection)
    head = head_revision()
    if current == head:
        return
    if not auto:
        raise SchemaOutOfDate(
            f"database schema is at {current or ('pre-Alembic' if legacy else 'empty')}, "
            f"this build needs {head}: run `alembic upgrade head`"
        )
    if legacy:
        _adopt_legacy(connection)
    command.upgrade(alembic_config(connection), "head")
    log.info(
        "database migrated from %s to %s",
        "pre-Alembic" if legacy else current or "empty", head,
    )


async def init_db() -> None:
    """Bring the schema to the latest Alembic revision, or check that it is.

    All in one transaction under an advisory lock, so instances starting
    together migrate once and a failed migration leaves nothing half done
    (Postgres DDL is transactional). With DB_AUTO_MIGRATE=false the service
    only checks, and refuses to start on an out-of-date schema: run
    `alembic upgrade head` as a deploy step instead.
    """
    async with engine.begin() as conn:
        await conn.run_sync(_migrate, settings.db_auto_migrate)


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding a session."""
    async with async_session() as session:
        yield session
