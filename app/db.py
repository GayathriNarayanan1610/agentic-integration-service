"""Async database engine and session factory (SQLAlchemy 2.0 + asyncpg)."""
from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from .config import settings
from .models import Base

engine = create_async_engine(settings.database_url, pool_pre_ping=True, future=True)

async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


# Columns added after a table first shipped. create_all() never alters an
# existing table, so these idempotent statements bring an older database up to
# date. In a larger system this would be Alembic.
MIGRATIONS: tuple[str, ...] = (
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


async def init_db() -> None:
    """Create tables if they do not exist, then apply additive migrations.

    Fine for a service of this size / a portfolio project. In a larger system
    you would manage schema with Alembic migrations instead.
    """
    from sqlalchemy import text

    async with engine.begin() as conn:
        # Serialise schema changes when several instances start together.
        await conn.execute(text("SELECT pg_advisory_xact_lock(727001)"))
        await conn.run_sync(Base.metadata.create_all)
        for statement in MIGRATIONS:
            await conn.execute(text(statement))


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding a session."""
    async with async_session() as session:
        yield session
