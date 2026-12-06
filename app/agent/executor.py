"""Single execution path for every tool call.

    raw LLM args -> look up spec -> validate input -> run with timeout
                 -> validate output -> ToolResult envelope
                 -> retry if retryable, up to spec.max_attempts

Errors are classified once, here, into a stable `error_code` and a `retryable`
flag, so neither the LLM nor the API ever has to parse exception strings.
`SimulatedCrash` (a BaseException) deliberately passes straight through.
"""
from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from pydantic import ValidationError

from .. import faults
from ..config import settings
from ..policy import can_execute
from ..services.crm import CustomerNotFound
from . import registry
from .contracts import ToolResult
from .tools import ToolContext


def _validation_message(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ())) or "<root>"
        parts.append(f"{loc}: {err.get('msg')}")
    return "; ".join(parts)


def validate(name: str, raw_args: dict[str, Any]):
    """Return (spec, validated_args) or (spec|None, ToolResult error)."""
    spec = registry.get(name)
    if spec is None:
        return None, ToolResult.fail("unknown_tool", f"no tool named {name!r}")
    try:
        return spec, spec.input_model.model_validate(raw_args or {})
    except ValidationError as exc:
        return spec, ToolResult.fail("invalid_input", _validation_message(exc))


def authorize(spec: registry.ToolSpec, args, ctx: ToolContext) -> ToolResult | None:
    """Permission check that runs before every tool call (None = allowed)."""
    decision = can_execute(
        ctx.role, spec.name, spec.side_effect, args.model_dump(), scope=ctx.scope
    )
    if decision.allowed:
        return None
    return ToolResult.fail("permission_denied", decision.reason)


OnRetry = Callable[[int, ToolResult], Awaitable[None]]


def backoff(attempt: int) -> float:
    """Delay before attempt `attempt + 1`: exponential with full jitter."""
    base = settings.tool_retry_base_delay * (2 ** (attempt - 1))
    return random.uniform(base / 2, base)


async def run(
    spec: registry.ToolSpec, args, ctx: ToolContext, *, on_retry: OnRetry | None = None
) -> ToolResult:
    """Run a validated call, retrying retryable failures up to the tool's limit.

    `on_retry(attempt, failed_result)` is awaited before each retry, so the
    caller can audit every timeout, not just the last one.
    """
    denied = authorize(spec, args, ctx)
    if denied is not None:
        return denied
    attempt = 1
    while True:
        result = await _attempt(spec, args, ctx)
        result.attempts = attempt
        if result.status == "ok" or not result.retryable or attempt >= spec.max_attempts:
            return result
        if on_retry is not None:
            await on_retry(attempt, result)
        await asyncio.sleep(backoff(attempt))
        attempt += 1


async def _attempt(spec: registry.ToolSpec, args, ctx: ToolContext) -> ToolResult:
    try:
        async with asyncio.timeout(spec.timeout_s):
            await faults.apply(f"tool:{spec.name}")
            out = await spec.impl(args, ctx)
        return ToolResult.ok(out)
    except TimeoutError:
        return ToolResult.fail("timeout", f"{spec.name} exceeded {spec.timeout_s}s", retryable=True)
    except CustomerNotFound as exc:
        return ToolResult.fail("not_found", str(exc))
    except ValidationError as exc:  # upstream returned something off-contract
        return ToolResult.fail("internal", f"output contract violated: {_validation_message(exc)}")
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code == 404:
            return ToolResult.fail("not_found", str(exc))
        return ToolResult.fail("upstream_unavailable", str(exc), retryable=code >= 500 or code == 429)
    except (httpx.TransportError, httpx.TimeoutException) as exc:
        return ToolResult.fail("upstream_unavailable", str(exc), retryable=True)
    except Exception as exc:  # noqa: BLE001 - surfaced to the agent, not swallowed
        return ToolResult.fail("internal", f"{type(exc).__name__}: {exc}")


async def execute(
    name: str, raw_args: dict[str, Any], ctx: ToolContext, *, on_retry: OnRetry | None = None
) -> ToolResult:
    spec, validated = validate(name, raw_args)
    if isinstance(validated, ToolResult):
        return validated
    return await run(spec, validated, ctx, on_retry=on_retry)
