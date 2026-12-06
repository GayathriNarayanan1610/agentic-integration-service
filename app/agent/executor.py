"""Single execution path for every tool call.

    raw LLM args -> look up spec -> validate input -> run with timeout
                 -> validate output -> ToolResult envelope

Errors are classified once, here, into a stable `error_code` and a `retryable`
flag, so neither the LLM nor the API ever has to parse exception strings.
`SimulatedCrash` (a BaseException) deliberately passes straight through.
"""
from __future__ import annotations

import asyncio
from typing import Any

import httpx
from pydantic import ValidationError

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


async def run(spec: registry.ToolSpec, args, ctx: ToolContext) -> ToolResult:
    try:
        async with asyncio.timeout(spec.timeout_s):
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


async def execute(name: str, raw_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    spec, validated = validate(name, raw_args)
    if isinstance(validated, ToolResult):
        return validated
    return await run(spec, validated, ctx)
