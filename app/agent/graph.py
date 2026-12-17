"""The agent graph.

  START -> agent -> (tools | approval | END)
           tools    -> agent
           approval -> agent

The LLM (the `agent` node) chooses which tool to call; nothing is hard-coded.
Routing reads the tool registry: steps whose calls are all `read` tools go to
`tools`; any step containing a `write` (or an unknown tool) goes to `approval`,
where arguments are validated first, approval policy is applied, and the
action runs under a server-derived idempotency key.

Resume semantics: when a node calls interrupt() and is later resumed — or is
re-executed after a crash — LangGraph runs that node again from the top. So
everything before the side effect is idempotent:
  * the approval record is an upsert keyed on the action's idempotency key
  * "approval_requested" / "approval_resolved" are written only on the first
    transition (guarded in the database)
  * the ticket insert is ON CONFLICT DO NOTHING on the same key
"""
from __future__ import annotations

import json
import time
from typing import Annotated, TypedDict

from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt

from .. import audit
from ..context import set_actor, set_run_id
from ..faults import maybe_crash
from ..idempotency import action_key, args_hash
from ..services import tickets
from . import executor, registry
from .contracts import ToolResult
from .llm import call_llm, get_llm
from .prompts import system_prompt
from .tools import ToolContext

llm = None


def _get_llm():
    global llm
    if llm is None:
        llm = get_llm()
    return llm


class AgentState(TypedDict, total=False):
    messages: Annotated[list, add_messages]
    # Trusted, platform-supplied fields. The LLM never sets them.
    external_id: str  # source request id; idempotency keys derive from it
    customer_id: str  # the only customer this run may act on
    actor: dict  # {"name", "role"} of the authenticated caller who started the run


def _rid(config) -> str:
    return config["configurable"]["thread_id"]


def _trusted_outputs(messages: list) -> tuple[dict, dict]:
    """Scope and facts from our own successful tool results earlier in the run.

    ToolMessages are written by the tools/approval nodes, never by the model,
    so their content is trusted platform output.
    """
    scope: dict = {}
    facts: dict = {}
    for envelope in tool_results(messages, "lookup_customer"):
        if envelope.get("status") == "ok" and (envelope.get("data") or {}).get("domain"):
            scope["domain"] = envelope["data"]["domain"]
    for envelope in tool_results(messages, "enrich_company"):
        if envelope.get("status") == "ok":
            value = (envelope.get("data") or {}).get("estimated_account_value")
            if value is not None:
                facts["estimated_account_value"] = float(value)
    return scope, facts


def _ctx(state: AgentState, config) -> ToolContext:
    actor = state.get("actor") or {}
    scope, facts = _trusted_outputs(state.get("messages", []))
    if state.get("customer_id"):
        scope["customer_id"] = state["customer_id"]
    return ToolContext(
        run_id=_rid(config),
        external_id=state.get("external_id", ""),
        actor=actor.get("name", ""),
        role=actor.get("role"),
        scope=scope,
        facts=facts,
    )


def _tool_message(result: ToolResult, name: str, tool_call_id: str) -> ToolMessage:
    return ToolMessage(content=result.model_dump_json(), name=name, tool_call_id=tool_call_id)


_ERROR_EVENTS = {
    "invalid_input": "tool_validation_error",
    "unknown_tool": "tool_validation_error",
    "timeout": "tool_timeout",
    "permission_denied": "permission_denied",
    "approval_args_mismatch": "approval_args_mismatch",
    "approval_rejected": "action_rejected",
    "approval_expired": "action_expired",
}


async def _audit_result(name: str, result: ToolResult, duration_ms: int | None = None) -> None:
    timing = {} if duration_ms is None else {"duration_ms": duration_ms}
    if result.status == "ok":
        event = "duplicate_suppressed" if result.data and result.data.get("created") is False else "tool_result"
        await audit.record(event, name, {"output": result.data, "attempts": result.attempts, **timing})
    else:
        await audit.record(
            _ERROR_EVENTS.get(result.error_code, "tool_error"),
            name,
            {
                "error_code": result.error_code,
                "error": result.error,
                "retryable": result.retryable,
                "attempts": result.attempts,
                **timing,
            },
        )


def _on_tool_retry(name: str):
    async def on_retry(attempt: int, failed: ToolResult) -> None:
        # Every timed-out attempt is visible, not only the final outcome.
        event = "tool_timeout" if failed.error_code == "timeout" else "tool_retry"
        await audit.record(
            event, name,
            {"attempt": attempt, "error_code": failed.error_code, "error": failed.error, "will_retry": True},
        )

    return on_retry


async def _on_llm_retry(attempt: int, code: str, message: str) -> None:
    await audit.record("llm_retry", data={"attempt": attempt, "error_code": code, "error": message})


def _enter(config) -> None:
    """Stamp records written by this node with the run id and actor "agent"."""
    set_run_id(_rid(config))
    set_actor("agent")


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


async def agent_node(state: AgentState, config) -> dict:
    _enter(config)
    messages = [SystemMessage(content=system_prompt())] + state["messages"]
    started = time.perf_counter()
    ai: AIMessage = await call_llm(_get_llm(), messages, on_retry=_on_llm_retry)
    if ai.tool_calls:
        await audit.record(
            "llm_decision",
            data={
                "tool_calls": [{"name": tc["name"], "args": tc["args"]} for tc in ai.tool_calls],
                "duration_ms": _ms(started),
            },
        )
    else:
        await audit.record("llm_final", data={"content": ai.content, "duration_ms": _ms(started)})
    return {"messages": [ai]}


def route_after_agent(state: AgentState) -> str:
    last = state["messages"][-1]
    tool_calls = getattr(last, "tool_calls", None)
    if not tool_calls:
        return END
    if any(registry.is_write(tc["name"]) for tc in tool_calls):
        return "approval"
    return "tools"


async def _run_read(tc: dict, ctx: ToolContext) -> ToolMessage:
    await audit.record("tool_call", tc["name"], {"input": tc["args"]})
    started = time.perf_counter()
    result = await executor.execute(tc["name"], tc["args"], ctx, on_retry=_on_tool_retry(tc["name"]))
    await _audit_result(tc["name"], result, _ms(started))
    return _tool_message(result, tc["name"], tc["id"])


async def tools_node(state: AgentState, config) -> dict:
    """Execute read-only tools, with audit around every call."""
    _enter(config)
    ctx = _ctx(state, config)
    out = [await _run_read(tc, ctx) for tc in state["messages"][-1].tool_calls]
    maybe_crash("after_read_tool")
    return {"messages": out}


async def approval_node(state: AgentState, config) -> dict:
    """Run a step that contains write actions.

    Order for each write call: validate -> approval policy (may interrupt)
    -> execute idempotently. Invalid arguments are rejected before a human is
    ever asked to approve them. Read calls in the same step run normally.
    """
    _enter(config)
    run_id = _rid(config)
    ctx = _ctx(state, config)
    out: list[ToolMessage] = []

    for tc in state["messages"][-1].tool_calls:
        name = tc["name"]
        spec = registry.get(name)
        if spec is not None and spec.side_effect == "read":
            out.append(await _run_read(tc, ctx))
            continue

        spec, validated = executor.validate(name, tc["args"])
        if isinstance(validated, ToolResult):
            await _audit_result(name, validated)
            out.append(_tool_message(validated, name, tc["id"]))
            continue

        # Refuse what the caller may not do before any human is asked about it.
        denied = executor.authorize(spec, validated, ctx)
        if denied is not None:
            await _audit_result(name, denied)
            out.append(_tool_message(denied, name, tc["id"]))
            continue

        reason = spec.approval_reason(validated, ctx)
        if reason:
            refusal = await _approval_gate(run_id, name, validated, reason, tc, ctx)
            if refusal is not None:
                await _audit_result(name, refusal)
                out.append(_tool_message(refusal, name, tc["id"]))
                continue

        await audit.record("tool_call", name, {"input": tc["args"]})
        started = time.perf_counter()
        result = await executor.run(spec, validated, ctx, on_retry=_on_tool_retry(name))
        await _audit_result(name, result, _ms(started))
        out.append(_tool_message(result, name, tc["id"]))

    return {"messages": out}


async def _approval_gate(run_id, name, validated, reason, tc, ctx) -> ToolResult | None:
    """Get (or reuse) the human decision for this action.

    Returns None if the action may run, or the refusal to report instead.
    """
    action_id = action_key(name, ctx.external_id)
    proposal = validated.model_dump(exclude={"idempotency_key"})
    digest = args_hash(proposal)
    newly = await tickets.upsert_approval(
        run_id=run_id, tool_call_id=action_id, tool_name=name, proposal=proposal, reason=reason,
        args_hash=digest,
    )
    if newly:
        await audit.record(
            "approval_requested", name, {"proposal": proposal, "reason": reason, "args_hash": digest}
        )
    maybe_crash("after_approval_requested")

    # The decision is written to approval_requests by the API *before* the
    # graph resumes, so it survives a crash at any later point. If it is
    # already there (resume, or re-execution after a crash), use it and do not
    # pause; otherwise pause until a human decides or the approval expires.
    record = await _current_approval(run_id, action_id, name)
    if tickets.decision_from_record(record) is None:
        decision = interrupt(
            {
                "type": "approval_request",
                "action_id": action_id,
                "tool_call_id": tc["id"],
                "tool": name,
                "proposal": proposal,
                "reason": reason,
                "args_hash": digest,
                "expires_at": str(record.get("expires_at")) if record else None,
            }
        )
        maybe_crash("after_approval_decision")
        # First write wins, and the approval table is the source of truth:
        # if a decision is already recorded, that one stands, whatever value
        # the resume carried. resolve_approval also refuses an expired record.
        if await tickets.resolve_approval(
            run_id=run_id,
            tool_call_id=action_id,
            approved=bool((decision or {}).get("approved")),
            approver=(decision or {}).get("approver", "unknown"),
            note=(decision or {}).get("note"),
        ):
            await audit.record(
                "approval_resolved", name, {k: (decision or {}).get(k) for k in ("approved", "approver", "note")},
                actor=(decision or {}).get("approver") or "unknown",
            )
        record = await _current_approval(run_id, action_id, name)
    else:
        maybe_crash("after_approval_decision")

    decision = tickets.decision_from_record(record)
    if decision is None or not decision["approved"]:
        if decision and decision.get("expired"):
            return ToolResult.fail("approval_expired", f"approval for {name} expired; nothing was executed.")
        approver = (decision or {}).get("approver", "nobody")
        return ToolResult.fail("approval_rejected", f"{name} rejected by {approver}; escalated to a human owner.")
    if record.get("args_hash") and record["args_hash"] != digest:
        return ToolResult.fail(
            "approval_args_mismatch",
            f"{name} arguments differ from the ones {decision['approver']} approved; refusing to execute.",
        )
    return None


async def _current_approval(run_id: str, action_id: str, name: str) -> dict | None:
    """The stored approval, with expiry applied if its TTL has passed."""
    record = await tickets.get_approval(run_id=run_id, tool_call_id=action_id)
    if tickets.is_overdue(record):
        if await tickets.expire_approval(run_id=run_id, tool_call_id=action_id):
            await audit.record(
                "approval_expired", name, {"expires_at": str(record.get("expires_at"))},
                actor=tickets.EXPIRY_APPROVER,
            )
        record = await tickets.get_approval(run_id=run_id, tool_call_id=action_id)
    return record


def build_graph(checkpointer):
    g = StateGraph(AgentState)
    g.add_node("agent", agent_node)
    g.add_node("tools", tools_node)
    g.add_node("approval", approval_node)

    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", route_after_agent, {"tools": "tools", "approval": "approval", END: END})
    g.add_edge("tools", "agent")
    g.add_edge("approval", "agent")

    # AsyncPostgresSaver: every step is checkpointed, so a paused or crashed run
    # can be resumed by any instance after a restart.
    return g.compile(checkpointer=checkpointer)


def tool_results(messages: list, name: str) -> list[dict]:
    """Parsed ToolResult envelopes for every call to `name` in a message list."""
    found = []
    for m in messages:
        if isinstance(m, ToolMessage) and getattr(m, "name", None) == name:
            try:
                found.append(json.loads(m.content))
            except (ValueError, TypeError):
                continue
    return found
