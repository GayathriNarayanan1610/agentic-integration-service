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
from typing import Annotated, TypedDict

from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt

from .. import audit
from ..context import set_run_id
from ..faults import maybe_crash
from ..idempotency import action_key
from ..services import tickets
from . import executor, registry
from .contracts import ToolResult
from .llm import call_llm, get_llm
from .prompts import SYSTEM_PROMPT
from .tools import ToolContext

llm = None


def _get_llm():
    global llm
    if llm is None:
        llm = get_llm()
    return llm


class AgentState(TypedDict, total=False):
    messages: Annotated[list, add_messages]
    # Trusted, platform-supplied identity of the source request. Tools derive
    # idempotency keys from it; the LLM never sets it.
    external_id: str


def _rid(config) -> str:
    return config["configurable"]["thread_id"]


def _ctx(state: AgentState, config) -> ToolContext:
    return ToolContext(run_id=_rid(config), external_id=state.get("external_id", ""))


def _tool_message(result: ToolResult, name: str, tool_call_id: str) -> ToolMessage:
    return ToolMessage(content=result.model_dump_json(), name=name, tool_call_id=tool_call_id)


_ERROR_EVENTS = {
    "invalid_input": "tool_validation_error",
    "unknown_tool": "tool_validation_error",
    "timeout": "tool_timeout",
    "permission_denied": "permission_denied",
    "approval_args_mismatch": "approval_args_mismatch",
}


async def _audit_result(name: str, result: ToolResult) -> None:
    if result.status == "ok":
        event = "duplicate_suppressed" if result.data and result.data.get("created") is False else "tool_result"
        await audit.record(event, name, {"output": result.data, "attempts": result.attempts})
    else:
        await audit.record(
            _ERROR_EVENTS.get(result.error_code, "tool_error"),
            name,
            {
                "error_code": result.error_code,
                "error": result.error,
                "retryable": result.retryable,
                "attempts": result.attempts,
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


async def agent_node(state: AgentState, config) -> dict:
    set_run_id(_rid(config))
    messages = [SystemMessage(content=SYSTEM_PROMPT)] + state["messages"]
    ai: AIMessage = await call_llm(_get_llm(), messages, on_retry=_on_llm_retry)
    if ai.tool_calls:
        await audit.record(
            "llm_decision",
            data={"tool_calls": [{"name": tc["name"], "args": tc["args"]} for tc in ai.tool_calls]},
        )
    else:
        await audit.record("llm_final", data={"content": ai.content})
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
    result = await executor.execute(tc["name"], tc["args"], ctx, on_retry=_on_tool_retry(tc["name"]))
    await _audit_result(tc["name"], result)
    return _tool_message(result, tc["name"], tc["id"])


async def tools_node(state: AgentState, config) -> dict:
    """Execute read-only tools, with audit around every call."""
    set_run_id(_rid(config))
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
    set_run_id(_rid(config))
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

        reason = spec.approval_reason(validated)
        if reason:
            action_id = action_key(name, ctx.external_id)
            proposal = validated.model_dump(exclude={"idempotency_key"})
            newly = await tickets.upsert_approval(
                run_id=run_id, tool_call_id=action_id, tool_name=name, proposal=proposal, reason=reason,
            )
            if newly:
                await audit.record("approval_requested", name, {"proposal": proposal, "reason": reason})
            maybe_crash("after_approval_requested")

            # The decision is written to approval_requests by the API *before*
            # the graph resumes, so it survives a crash at any later point.
            # If it is already there (resume, or re-execution after a crash),
            # use it and do not pause; otherwise pause until a human decides.
            decision = tickets.decision_from_record(
                await tickets.get_approval(run_id=run_id, tool_call_id=action_id)
            )
            if decision is None:
                decision = interrupt(
                    {
                        "type": "approval_request",
                        "action_id": action_id,
                        "tool_call_id": tc["id"],
                        "tool": name,
                        "proposal": proposal,
                        "reason": reason,
                    }
                )
            maybe_crash("after_approval_decision")
            # First write wins: if a decision was recorded already, that one
            # stands, whatever value the resume carried.
            if await tickets.resolve_approval(
                run_id=run_id,
                tool_call_id=action_id,
                approved=bool(decision.get("approved")),
                approver=decision.get("approver", "unknown"),
                note=decision.get("note"),
            ):
                await audit.record(
                    "approval_resolved", name,
                    {k: decision.get(k) for k in ("approved", "approver", "note")},
                )
            decision = tickets.decision_from_record(
                await tickets.get_approval(run_id=run_id, tool_call_id=action_id)
            ) or decision
            approved = bool(decision.get("approved"))
            approver = decision.get("approver", "unknown")
            if not approved:
                rejected = ToolResult.fail(
                    "permission_denied",
                    f"{name} rejected by {approver}; escalated to a human owner.",
                )
                out.append(_tool_message(rejected, name, tc["id"]))
                continue

        await audit.record("tool_call", name, {"input": tc["args"]})
        result = await executor.run(spec, validated, ctx, on_retry=_on_tool_retry(name))
        await _audit_result(name, result)
        out.append(_tool_message(result, name, tc["id"]))

    return {"messages": out}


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
