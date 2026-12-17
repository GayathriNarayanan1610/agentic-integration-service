"""Append-only, hash-chained audit trail.

Every meaningful step in a run is written here: the LLM's decision, each tool
call with its inputs, outputs and duration, approval requests and their
resolution, permission refusals and the run's outcome. Each row records who
acted (`actor`: a principal, "agent" or "system:*"), what came of it
(`outcome`), and the run's `trace_id`, which is also the Langfuse trace id, so
an audit row and its trace can be joined.

Tamper evidence: rows of one run form a hash chain.

    hash = sha256(jsonb_build_array(run_id, seq, ts, event_type, tool_name,
                                    actor, outcome, trace_id, data, prev_hash))

`prev_hash` is the previous row's hash (64 zeros for the first). Editing,
deleting or reordering any row breaks the chain from that row on, and
`agent_runs.audit_head` / `audit_count` hold the latest hash and length, so
cutting rows off the end is caught too. The hash is computed by Postgres over
the JSONB text form, so writer and verifier hash exactly the same bytes.
This is tamper-*evident*, not tamper-proof: someone who can rewrite the whole
chain and the head can forge it; ship the head to external storage for that.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text

from . import metrics
from .context import get_actor, get_run_id
from .db import async_session
from .logging_config import get_logger

logger = get_logger(__name__)

GENESIS = "0" * 64

# Outcome recorded with each event type (anything else is "ok").
_OUTCOMES = {
    "permission_denied": "denied",
    "approval_args_mismatch": "denied",
    "tool_validation_error": "rejected",
    "action_rejected": "rejected",
    "approval_expired": "expired",
    "action_expired": "expired",
    "run_expired": "expired",
    "tool_error": "error",
    "tool_timeout": "error",
    "tool_retry": "error",
    "llm_retry": "error",
    "run_failed": "error",
    "approval_requested": "pending",
    "run_paused": "pending",
}


def trace_id_for(run_id: str) -> str:
    """W3C/Langfuse-style trace id (32 lowercase hex) for a run."""
    return uuid.UUID(run_id).hex


def _hash_sql(alias: str) -> str:
    a = alias
    return (
        "encode(sha256(convert_to(jsonb_build_array("
        f"{a}.run_id::text, {a}.seq, "
        f"to_char({a}.ts AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US'), "
        f"{a}.event_type, {a}.tool_name, {a}.actor, {a}.outcome, {a}.trace_id, "
        f"{a}.data, {a}.prev_hash)::text, 'UTF8')), 'hex')"
    )


_INSERT = text(
    f"""
    WITH prev AS (
        SELECT seq, hash FROM audit_events
        WHERE run_id = CAST(:run_id AS uuid) AND seq IS NOT NULL
        ORDER BY seq DESC LIMIT 1
    ), v AS (
        SELECT CAST(:id AS uuid) AS id,
               CAST(:run_id AS uuid) AS run_id,
               COALESCE((SELECT seq FROM prev), 0) + 1 AS seq,
               CAST(:ts AS timestamptz) AS ts,
               CAST(:event_type AS varchar) AS event_type,
               CAST(:tool_name AS varchar) AS tool_name,
               CAST(:actor AS varchar) AS actor,
               CAST(:outcome AS varchar) AS outcome,
               CAST(:trace_id AS varchar) AS trace_id,
               CAST(:data AS jsonb) AS data,
               COALESCE((SELECT hash FROM prev), :genesis) AS prev_hash
    )
    INSERT INTO audit_events
        (id, run_id, seq, ts, event_type, tool_name, actor, outcome, trace_id, data, prev_hash, hash)
    SELECT v.id, v.run_id, v.seq, v.ts, v.event_type, v.tool_name, v.actor, v.outcome,
           v.trace_id, v.data, v.prev_hash, {_hash_sql("v")}
    FROM v
    RETURNING seq, hash
    """
)


async def record(
    event_type: str,
    tool_name: str | None = None,
    data: dict[str, Any] | None = None,
    *,
    actor: str | None = None,
    outcome: str | None = None,
) -> None:
    run_id = get_run_id()
    actor = actor or get_actor()
    outcome = outcome or _OUTCOMES.get(event_type, "ok")
    async with async_session() as session:
        # One writer per run at a time, so seq and prev_hash cannot race.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:rid, 0))"), {"rid": run_id}
        )
        row = (
            await session.execute(
                _INSERT,
                {
                    "id": str(uuid.uuid4()),
                    "run_id": run_id,
                    "ts": datetime.now(timezone.utc),
                    "event_type": event_type,
                    "tool_name": tool_name,
                    "actor": actor,
                    "outcome": outcome,
                    "trace_id": trace_id_for(run_id),
                    "data": json.dumps(data or {}, default=str),
                    "genesis": GENESIS,
                },
            )
        ).one()
        await session.execute(
            text(
                "UPDATE agent_runs SET audit_head = :hash, audit_count = :seq "
                "WHERE id = CAST(:rid AS uuid)"
            ),
            {"hash": row.hash, "seq": row.seq, "rid": run_id},
        )
        await session.commit()
    metrics.observe_event(event_type, tool_name, data or {})
    logger.info(
        "audit",
        extra={"event_type": event_type, "tool_name": tool_name, "actor": actor, "outcome": outcome,
               "trace_id": trace_id_for(run_id), "seq": row.seq},
    )


async def list_events(run_id: str) -> list[dict[str, Any]]:
    async with async_session() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT seq, ts, event_type, tool_name, actor, outcome, trace_id, data, hash "
                    "FROM audit_events WHERE run_id = CAST(:rid AS uuid) "
                    "ORDER BY seq NULLS FIRST, ts"
                ),
                {"rid": run_id},
            )
        ).all()
    return [
        {
            "seq": r.seq,
            "ts": r.ts.isoformat() if r.ts else None,
            "event_type": r.event_type,
            "tool_name": r.tool_name,
            "actor": r.actor,
            "outcome": r.outcome,
            "trace_id": r.trace_id,
            "data": r.data,
            "hash": r.hash,
        }
        for r in rows
    ]


async def verify_chain(run_id: str) -> dict[str, Any]:
    """Recompute the chain for a run and report every break found."""
    async with async_session() as session:
        rows = (
            await session.execute(
                text(
                    f"SELECT e.seq, e.event_type, e.hash, e.prev_hash, {_hash_sql('e')} AS expected, "
                    "LAG(e.hash) OVER (ORDER BY e.seq) AS previous "
                    "FROM audit_events e WHERE e.run_id = CAST(:rid AS uuid) AND e.seq IS NOT NULL "
                    "ORDER BY e.seq"
                ),
                {"rid": run_id},
            )
        ).all()
        head = (
            await session.execute(
                text("SELECT audit_head, audit_count FROM agent_runs WHERE id = CAST(:rid AS uuid)"),
                {"rid": run_id},
            )
        ).one_or_none()
        legacy = (
            await session.execute(
                text("SELECT count(*) FROM audit_events WHERE run_id = CAST(:rid AS uuid) AND seq IS NULL"),
                {"rid": run_id},
            )
        ).scalar_one()

    problems: list[dict[str, Any]] = []
    for i, r in enumerate(rows, start=1):
        if r.seq != i:
            problems.append({"seq": r.seq, "problem": f"expected seq {i} (row missing or reordered)"})
        if r.prev_hash != (r.previous or GENESIS):
            problems.append({"seq": r.seq, "problem": "prev_hash does not match the previous row"})
        if r.hash != r.expected:
            problems.append({"seq": r.seq, "problem": "row content does not match its hash"})
    last = rows[-1] if rows else None
    if head is not None and head.audit_head is not None:
        if last is None or head.audit_head != last.hash or head.audit_count != last.seq:
            problems.append({"seq": head.audit_count, "problem": "chain head does not match the run record (rows removed?)"})
    return {
        "run_id": run_id,
        "valid": not problems,
        "events": len(rows),
        "head": last.hash if last else None,
        "unchained_legacy_events": legacy,
        "problems": problems,
    }
