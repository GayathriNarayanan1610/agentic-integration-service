"""Langfuse tracing for agent runs (optional).

When LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set (and the `langfuse`
package is installed), every graph invocation gets a Langfuse callback whose
trace id is the run's trace id (`audit.trace_id_for(run_id)`, the run UUID as
32 hex). Every LLM call, tool step and graph node of the run, including the
segments before and after a human approval and after crash recovery, lands
in one Langfuse trace, and that id is stamped on every audit row.

Without keys this is a no-op, so tests and local runs need no account.
"""
from __future__ import annotations

from typing import Any

from .audit import trace_id_for
from .config import settings
from .logging_config import get_logger

logger = get_logger(__name__)
_warned = False
_langfuse = None  # the configured client, created on first use


def enabled() -> bool:
    return bool(settings.langfuse_public_key and settings.langfuse_secret_key)


def init(**overrides: Any):
    """Create the Langfuse client from settings. Spans are exported in a
    background thread, so a slow or unreachable Langfuse never blocks a run.
    `overrides` go to the client (tests pass an in-memory span_exporter)."""
    global _langfuse
    from langfuse import Langfuse

    _langfuse = Langfuse(
        public_key=settings.langfuse_public_key,
        secret_key=settings.langfuse_secret_key,
        host=settings.langfuse_host,
        **overrides,
    )
    return _langfuse


def shutdown() -> None:
    """Flush pending spans (called when the service stops)."""
    global _langfuse
    if _langfuse is not None:
        _langfuse.shutdown()
        _langfuse = None


def callbacks_for(run_id: str) -> list[Any]:
    global _warned
    if not enabled():
        return []
    try:
        from langfuse.langchain import CallbackHandler
    except ImportError:
        if not _warned:
            logger.warning("LANGFUSE_* keys are set but the langfuse package is not installed")
            _warned = True
        return []
    if _langfuse is None:
        init()  # registers the configured client before the handler looks it up
    return [
        CallbackHandler(
            public_key=settings.langfuse_public_key,
            trace_context={"trace_id": trace_id_for(run_id)},
        )
    ]


def run_config(run_id: str, base: dict[str, Any]) -> dict[str, Any]:
    """Graph config with tracing callbacks and searchable metadata attached."""
    callbacks = callbacks_for(run_id)
    if not callbacks:
        return base
    return {
        **base,
        "callbacks": callbacks,
        "metadata": {"run_id": run_id, "langfuse_session_id": run_id, "langfuse_tags": ["agent-run"]},
    }
