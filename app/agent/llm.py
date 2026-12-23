"""LLM provider.

`azure` mode uses Azure OpenAI and `openai` mode any OpenAI-compatible
chat-completions API (OpenAI, Ollama, Groq, Gemini, ...), both via
langchain-openai. `mock` mode is a
deterministic planner that walks the same lookup -> enrich -> create_ticket ->
summarise path, so the whole service (and its tests) runs with no credentials
and no network. Being able to exercise the agent offline is a real production
asset, not just a demo convenience.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable

import httpx
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from .. import faults
from ..config import settings
from ..policy import suggest_priority
from .registry import langchain_tools


def _first_human_json(messages: list) -> dict:
    for m in messages:
        if isinstance(m, HumanMessage):
            try:
                return json.loads(m.content)
            except (ValueError, TypeError):
                return {}
    return {}


def _tool_result(messages: list, name: str) -> dict | None:
    """Return the tool's `data` on success, the whole envelope on error."""
    for m in messages:
        if isinstance(m, ToolMessage) and getattr(m, "name", None) == name:
            try:
                envelope = json.loads(m.content)
            except (ValueError, TypeError):
                return None
            if envelope.get("status") == "ok":
                return envelope.get("data") or {}
            return envelope
    return None


class MockPlanner:
    """A stand-in for a tool-calling chat model. Same interface: bind_tools + ainvoke."""

    def bind_tools(self, _tools):
        return self

    async def ainvoke(self, messages: list, *args, **kwargs) -> AIMessage:
        support = _first_human_json(messages)

        if _tool_result(messages, "lookup_customer") is None:
            return AIMessage(
                content="",
                tool_calls=[{
                    "name": "lookup_customer",
                    "args": {"customer_id": support.get("customer_id", "")},
                    "id": "call_lookup",
                    "type": "tool_call",
                }],
            )

        crm = _tool_result(messages, "lookup_customer") or {}
        if crm.get("status") == "error":
            # Follow the prompt's rule: a non-retryable failure ends the run
            # with a summary instead of pressing on with bad data.
            return AIMessage(
                content=f"Could not process request: {crm.get('error_code')} - {crm.get('error')}"
            )

        enrich = _tool_result(messages, "enrich_company")
        if enrich is not None and enrich.get("status") == "error":
            return AIMessage(
                content=f"Could not enrich account: {enrich.get('error_code')} - {enrich.get('error')}"
            )

        if _tool_result(messages, "enrich_company") is None:
            return AIMessage(
                content="",
                tool_calls=[{
                    "name": "enrich_company",
                    "args": {"domain": crm.get("domain", "")},
                    "id": "call_enrich",
                    "type": "tool_call",
                }],
            )

        if _tool_result(messages, "create_ticket") is None:
            enrich = _tool_result(messages, "enrich_company") or {}
            value = float(enrich.get("estimated_account_value", 0.0))
            return AIMessage(
                content="",
                tool_calls=[{
                    "name": "create_ticket",
                    "args": {
                        "customer_id": support.get("customer_id", ""),
                        "subject": support.get("subject", ""),
                        "description": support.get("message", ""),
                        "priority": suggest_priority(value, settings.high_value_threshold),
                        "estimated_value": value,
                    },
                    "id": "call_ticket",
                    "type": "tool_call",
                }],
            )

        ticket = _tool_result(messages, "create_ticket") or {}
        enrich = _tool_result(messages, "enrich_company") or {}
        if ticket.get("status") == "error":
            return AIMessage(
                content=f"Ticket not created: {ticket.get('error_code')} - {ticket.get('error')}"
            )
        return AIMessage(
            content=(
                f"Created ticket {ticket.get('ticket_id')} for customer "
                f"{support.get('customer_id')} at priority "
                f"{suggest_priority(float(enrich.get('estimated_account_value', 0)), settings.high_value_threshold)} "
                f"(estimated account value {enrich.get('estimated_account_value')})."
            )
        )


LLM_MODES = ("mock", "azure", "openai")


def get_llm():
    if settings.llm_mode not in LLM_MODES:
        # Never fall back to the mock silently: an evaluation would then score
        # the scripted planner and record it under a real model's name.
        raise ValueError(f"LLM_MODE={settings.llm_mode!r}: expected one of {', '.join(LLM_MODES)}")
    if settings.llm_mode == "openai":
        from langchain_openai import ChatOpenAI

        if not settings.openai_model:
            raise ValueError("LLM_MODE=openai needs OPENAI_MODEL")
        if not settings.openai_api_key and not settings.openai_base_url:
            raise ValueError("LLM_MODE=openai needs OPENAI_API_KEY, or OPENAI_BASE_URL for a local server")
        return ChatOpenAI(
            model=settings.openai_model,
            base_url=settings.openai_base_url,
            # Local servers ignore the key, but the client insists on one.
            api_key=settings.openai_api_key or "unused",
            temperature=settings.llm_temperature,
            timeout=settings.llm_timeout_seconds,
            max_retries=0,
        ).bind_tools(langchain_tools())
    if settings.llm_mode == "azure":
        from langchain_openai import AzureChatOpenAI

        return AzureChatOpenAI(
            azure_endpoint=settings.azure_openai_endpoint,
            api_key=settings.azure_openai_api_key,
            azure_deployment=settings.azure_openai_deployment,
            api_version=settings.azure_openai_api_version,
            temperature=settings.llm_temperature,
            # Retries and the deadline are owned by call_llm below, so the SDK
            # must not add its own hidden retry loop on top.
            timeout=settings.llm_timeout_seconds,
            max_retries=0,
        ).bind_tools(langchain_tools())
    return MockPlanner().bind_tools(langchain_tools())


# --------------------------------------------------------------------------- #
# Timeout + bounded retry around every model call
# --------------------------------------------------------------------------- #
class LLMUnavailable(Exception):
    """The model could not be reached within its timeout/attempt budget."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code  # "llm_timeout" | "llm_unavailable"


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.TransportError, httpx.TimeoutException)):
        return True
    try:
        import openai
    except ImportError:  # pragma: no cover
        return False
    transient = (
        openai.APITimeoutError,
        openai.APIConnectionError,
        openai.RateLimitError,
        openai.InternalServerError,
    )
    return isinstance(exc, transient)


def _retry_delay(attempt: int, exc: BaseException | None) -> float:
    """Backoff, except after a 429: wait as long as the provider asks (capped).

    Millisecond backoff is useless against a per-minute quota; it just burns
    the remaining attempts inside the same minute.
    """
    from .executor import backoff

    if exc is None or type(exc).__name__ != "RateLimitError":
        return backoff(attempt)
    cap = settings.llm_rate_limit_max_wait_seconds
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}
    for name in ("retry-after", "x-ratelimit-reset-requests"):
        value = headers.get(name)
        try:
            return min(cap, max(0.0, float(str(value).rstrip("s"))))
        except (TypeError, ValueError):
            continue
    return cap


OnLLMRetry = Callable[[int, str, str], Awaitable[None]]


async def call_llm(model, messages: list, *, on_retry: OnLLMRetry | None = None) -> AIMessage:
    """Invoke the model with a per-call timeout and bounded retries.

    Transient failures (timeout, connection error, 429, 5xx) are retried up to
    LLM_MAX_ATTEMPTS with jittered backoff; anything else is a bug and is
    raised immediately. When the budget is spent, LLMUnavailable is raised and
    the run fails cleanly with a stable error code.
    """
    from .executor import backoff  # local import: executor imports registry, as do we

    attempts = max(1, settings.llm_max_attempts)
    for attempt in range(1, attempts + 1):
        last_exc: BaseException | None = None
        try:
            async with asyncio.timeout(settings.llm_timeout_seconds):
                await faults.apply("llm")
                return await model.ainvoke(messages)
        except TimeoutError:
            code, message = "llm_timeout", f"model call exceeded {settings.llm_timeout_seconds}s"
        except Exception as exc:  # noqa: BLE001 - classified below
            if not _is_transient(exc):
                raise
            last_exc = exc
            code, message = "llm_unavailable", f"{type(exc).__name__}: {exc}"
        if attempt == attempts:
            raise LLMUnavailable(code, f"{message} (after {attempts} attempts)")
        if on_retry is not None:
            await on_retry(attempt, code, message)
        await asyncio.sleep(_retry_delay(attempt, last_exc))
    raise AssertionError("unreachable")  # pragma: no cover
