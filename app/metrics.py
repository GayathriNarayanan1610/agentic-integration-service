"""Prometheus metrics, and the background jobs that keep them current.

Two sources:

* Event counters, fed from audit events (`observe_event` is called by
  `audit.record` after each row commits). The audit trail is already the one
  place every run, tool call, retry, approval and refusal is reported, so the
  metrics cannot drift from it.
* State gauges (runs per status, pending approvals and their age, orphaned
  runs) and audit-chain verification, refreshed from Postgres by background
  loops. They describe shared state, so every replica reports the same values.

Counters are per process: with several workers, sum them in PromQL.
Alert rules that use these metrics live in ops/prometheus/alerts.yml.
"""
from __future__ import annotations

import asyncio
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram
from sqlalchemy import text

from .config import settings
from .db import async_session
from .logging_config import get_logger

logger = get_logger(__name__)

REGISTRY = CollectorRegistry(auto_describe=True)

_SECONDS = (0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)

RUNS_FINISHED = Counter(
    "agent_runs_finished_total", "Runs that reached a final status.",
    ["status", "error_code"], registry=REGISTRY,
)
RUNS_STARTED = Counter("agent_runs_started_total", "Runs started.", ["role"], registry=REGISTRY)
TOOL_CALLS = Counter(
    "agent_tool_calls_total", "Tool calls by final outcome.", ["tool", "outcome", "error_code"], registry=REGISTRY,
)
TOOL_DURATION = Histogram(
    "agent_tool_call_duration_seconds", "Tool call duration, all attempts included.",
    ["tool"], buckets=_SECONDS, registry=REGISTRY,
)
TOOL_RETRIES = Counter(
    "agent_tool_retries_total", "Retried tool attempts.", ["tool", "error_code"], registry=REGISTRY,
)
LLM_CALLS = Counter("agent_llm_calls_total", "Model calls that returned.", ["kind"], registry=REGISTRY)
LLM_DURATION = Histogram(
    "agent_llm_call_duration_seconds", "Model call duration, retries included.",
    buckets=_SECONDS, registry=REGISTRY,
)
LLM_RETRIES = Counter("agent_llm_retries_total", "Retried model calls.", ["error_code"], registry=REGISTRY)
PERMISSION_DENIED = Counter(
    "agent_permission_denied_total", "Actions refused by policy.", ["tool"], registry=REGISTRY,
)
VALIDATION_REJECTED = Counter(
    "agent_tool_validation_rejected_total", "Tool calls rejected by their input contract.", ["tool"],
    registry=REGISTRY,
)
APPROVAL_DECISIONS = Counter(
    "agent_approval_decisions_total", "Approval outcomes.", ["decision"], registry=REGISTRY,
)
ARGS_MISMATCH = Counter(
    "agent_approval_args_mismatch_total", "Approved actions refused because their arguments changed.",
    registry=REGISTRY,
)
RECOVERIES = Counter("agent_run_recoveries_total", "Orphaned runs taken over.", ["path"], registry=REGISTRY)
DUPLICATES = Counter(
    "agent_duplicate_actions_suppressed_total", "Writes that hit an existing idempotency key.", ["tool"],
    registry=REGISTRY,
)

RUNS_BY_STATUS = Gauge("agent_runs", "Runs by current status.", ["status"], registry=REGISTRY)
RUNS_ORPHANED = Gauge(
    "agent_runs_orphaned", "Runs still 'running' whose lease has expired (not yet recovered).", registry=REGISTRY,
)
APPROVALS_PENDING = Gauge("agent_approvals_pending", "Approvals waiting for a human.", registry=REGISTRY)
APPROVAL_OLDEST = Gauge(
    "agent_approval_oldest_pending_seconds", "Age of the oldest pending approval.", registry=REGISTRY,
)
APPROVALS_EXPIRING = Gauge(
    "agent_approvals_expiring_soon", "Pending approvals that expire within APPROVAL_EXPIRY_WARNING_SECONDS.",
    registry=REGISTRY,
)
AUDIT_VERIFICATIONS = Counter(
    "agent_audit_chain_verifications_total", "Audit hash-chain checks.", ["result"], registry=REGISTRY,
)
AUDIT_BROKEN = Gauge(
    "agent_audit_chain_broken_runs", "Runs whose audit chain failed verification in the last pass.",
    registry=REGISTRY,
)
JOB_LAST_SUCCESS = Gauge(
    "agent_background_job_last_success_timestamp_seconds", "When a background job last completed.",
    ["job"], registry=REGISTRY,
)

_RUN_END = {"run_completed": "completed", "run_failed": "failed", "run_expired": "expired"}


def observe_event(event_type: str, tool_name: str | None, data: dict[str, Any]) -> None:
    """Update counters from one audit event. Never raises."""
    try:
        _observe(event_type, tool_name or "", data or {})
    except Exception:  # noqa: BLE001 - metrics must never break a run
        logger.exception("metrics update failed", extra={"event_type": event_type})


def _seconds(data: dict[str, Any]) -> float | None:
    ms = data.get("duration_ms")
    return None if ms is None else ms / 1000


def _observe(event: str, tool: str, data: dict[str, Any]) -> None:
    if event in _RUN_END:
        RUNS_FINISHED.labels(_RUN_END[event], data.get("error_code") or "").inc()
    elif event == "run_started":
        RUNS_STARTED.labels(data.get("role") or "").inc()
    elif event in ("tool_result", "duplicate_suppressed"):
        TOOL_CALLS.labels(tool, "ok", "").inc()
        if event == "duplicate_suppressed":
            DUPLICATES.labels(tool).inc()
    elif event in ("tool_error", "tool_timeout", "tool_retry") and not data.get("will_retry"):
        TOOL_CALLS.labels(tool, "error", data.get("error_code") or "").inc()
    elif event == "tool_validation_error":
        VALIDATION_REJECTED.labels(tool).inc()
        TOOL_CALLS.labels(tool, "rejected", data.get("error_code") or "").inc()
    elif event == "permission_denied":
        PERMISSION_DENIED.labels(tool or data.get("action", "")).inc()
    elif event in ("llm_decision", "llm_final"):
        LLM_CALLS.labels("tool_call" if event == "llm_decision" else "final").inc()
    elif event == "llm_retry":
        LLM_RETRIES.labels(data.get("error_code") or "").inc()
    elif event == "approval_resolved":
        APPROVAL_DECISIONS.labels("approved" if data.get("approved") else "rejected").inc()
    elif event == "approval_expired":
        APPROVAL_DECISIONS.labels("expired").inc()
    elif event == "approval_args_mismatch":
        ARGS_MISMATCH.inc()
    elif event == "run_recovered":
        RECOVERIES.labels(data.get("path") or "").inc()

    if event in ("tool_timeout", "tool_retry") and data.get("will_retry"):
        TOOL_RETRIES.labels(tool, data.get("error_code") or "").inc()
    seconds = _seconds(data)
    if seconds is not None:
        if event in ("llm_decision", "llm_final"):
            LLM_DURATION.observe(seconds)
        elif tool:
            TOOL_DURATION.labels(tool).observe(seconds)


# --------------------------------------------------------------------------- #
# State gauges
# --------------------------------------------------------------------------- #
STATUSES = ("running", "awaiting_approval", "completed", "failed", "expired")


async def refresh_state() -> None:
    async with async_session() as s:
        counts = dict((await s.execute(text("SELECT status, count(*) FROM agent_runs GROUP BY status"))).all())
        orphaned = (
            await s.execute(text(
                "SELECT count(*) FROM agent_runs WHERE status = 'running' AND lease_expires_at <= now()"
            ))
        ).scalar_one()
        pending, oldest, expiring = (
            await s.execute(
                text(
                    "SELECT count(*), "
                    "COALESCE(EXTRACT(EPOCH FROM now() - min(created_at)), 0), "
                    "count(*) FILTER (WHERE expires_at <= now() + make_interval(secs => :warn)) "
                    "FROM approval_requests WHERE status = 'pending'"
                ),
                {"warn": settings.approval_expiry_warning_seconds},
            )
        ).one()
    for status in set(STATUSES) | set(counts):
        RUNS_BY_STATUS.labels(status).set(counts.get(status, 0))
    RUNS_ORPHANED.set(orphaned)
    APPROVALS_PENDING.set(pending)
    APPROVAL_OLDEST.set(float(oldest))
    APPROVALS_EXPIRING.set(expiring)


# --------------------------------------------------------------------------- #
# Continuous audit verification
# --------------------------------------------------------------------------- #
_broken: set[str] = set()


async def verify_recent_audits() -> list[dict[str, Any]]:
    """Re-verify the audit chains of runs that changed within the window.

    A broken chain is logged at ERROR with its problems, counted, and kept in
    `agent_audit_chain_broken_runs` until a later pass finds it intact.
    """
    from . import audit

    async with async_session() as s:
        run_ids = [
            str(r)
            for r in (
                await s.execute(
                    text(
                        "SELECT id FROM agent_runs "
                        "WHERE updated_at >= now() - make_interval(secs => :window) "
                        "   OR id::text = ANY(:broken) "
                        "ORDER BY updated_at DESC LIMIT :limit"
                    ),
                    {
                        "window": settings.audit_verify_window_seconds,
                        "broken": list(_broken),
                        "limit": settings.audit_verify_batch,
                    },
                )
            ).scalars()
        ]
    broken = []
    for run_id in run_ids:
        verdict = await audit.verify_chain(run_id)
        if verdict["valid"]:
            AUDIT_VERIFICATIONS.labels("valid").inc()
            _broken.discard(run_id)
            continue
        AUDIT_VERIFICATIONS.labels("broken").inc()
        if run_id not in _broken:
            logger.error(
                "audit chain verification failed",
                extra={"run_id": run_id, "problems": verdict["problems"]},
            )
        _broken.add(run_id)
        broken.append(verdict)
    AUDIT_BROKEN.set(len(_broken))
    return broken


async def _loop(name: str, job, interval: float) -> None:
    while True:
        try:
            await job()
            JOB_LAST_SUCCESS.labels(name).set_to_current_time()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("background job failed", extra={"job": name})
        await asyncio.sleep(interval)


def background_jobs() -> list:
    """Coroutines for the lifespan to run (empty when switched off)."""
    jobs = []
    if settings.metrics_refresh_seconds > 0:
        jobs.append(_loop("metrics_refresh", refresh_state, settings.metrics_refresh_seconds))
    if settings.audit_verify_interval_seconds > 0:
        jobs.append(_loop("audit_verify", verify_recent_audits, settings.audit_verify_interval_seconds))
    return jobs
