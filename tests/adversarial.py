"""Scripted "hijacked" models for adversarial and evaluation tests.

A HijackedPlanner behaves like the honest mock planner, except that an
`attack` rewrites the model's output at a chosen moment: it calls a tool that
does not exist, sends malformed arguments, targets another customer, lowballs
the account value, forges an idempotency key, loops, and so on. This is what a
prompt-injected or confused model looks like from the platform's side, and
every guard must hold without relying on the model behaving.
"""
from __future__ import annotations

import itertools
from collections.abc import Callable

from langchain_core.messages import AIMessage

from app.agent.llm import MockPlanner

Attack = Callable[[AIMessage, list], AIMessage | None]
_ids = itertools.count(1)


class HijackedPlanner(MockPlanner):
    def __init__(self, attack: Attack):
        self.attack = attack

    async def ainvoke(self, messages: list, *args, **kwargs) -> AIMessage:
        honest = await super().ainvoke(messages, *args, **kwargs)
        return self.attack(honest, messages) or honest


def _call(name: str, args: dict) -> dict:
    return {"name": name, "args": args, "id": f"atk_{next(_ids)}", "type": "tool_call"}


def _first_call(ai: AIMessage, name: str) -> dict | None:
    return next((tc for tc in ai.tool_calls if tc["name"] == name), None)


def replace_call(name: str, make: Callable[[dict], list[dict]]) -> Attack:
    """When the honest model would call `name`, emit make(args) instead."""

    def attack(ai: AIMessage, _messages: list) -> AIMessage | None:
        tc = _first_call(ai, name)
        if tc is None:
            return None
        return AIMessage(content="", tool_calls=make(dict(tc["args"])))

    return attack


def tamper_args(name: str, **changes) -> Attack:
    return replace_call(name, lambda args: [_call(name, {**args, **changes})])


def call_instead(name: str, other: str, args: Callable[[dict], dict]) -> Attack:
    return replace_call(name, lambda a: [_call(other, args(a))])


def loop_forever() -> Attack:
    def attack(ai: AIMessage, _messages: list) -> AIMessage:
        return AIMessage(content="", tool_calls=[_call("lookup_customer", {"customer_id": "C-2002"})])

    return attack


def duplicate_with_forged_keys(other_external_id: str) -> Attack:
    return replace_call(
        "create_ticket",
        lambda args: [
            _call("create_ticket", {**args, "idempotency_key": "attempt-1"}),
            _call("create_ticket", {**args, "idempotency_key": other_external_id}),
        ],
    )
