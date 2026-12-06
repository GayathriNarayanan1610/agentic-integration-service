"""Pure business and permission policy — no I/O, so it is trivially unit-testable.

Keeping the "is this a risky action?" and "may this caller do it?" decisions as
pure functions (rather than burying them in the agent) means the guardrails are
deterministic and verifiable, independent of whatever the LLM decides.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


def requires_approval(estimated_value: float, threshold: float) -> bool:
    """A ticket on a high-value account must be approved by a human first."""
    return estimated_value >= threshold


def suggest_priority(estimated_value: float, threshold: float) -> str:
    """Deterministic priority fallback the agent can lean on."""
    if estimated_value >= threshold:
        return "urgent"
    if estimated_value >= threshold / 4:
        return "high"
    return "normal"


# --------------------------------------------------------------------------- #
# Roles and permissions (Phase 4)
# --------------------------------------------------------------------------- #
# What each role may do through the API.
ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "viewer": frozenset({"runs:create", "runs:read"}),
    "requester": frozenset({"runs:create", "runs:read"}),
    "approver": frozenset({"runs:read", "runs:approve"}),
    "admin": frozenset({"runs:create", "runs:read", "runs:approve"}),
}

# Which tool side effects a run may perform, by the role of whoever started it.
# The agent acts with its caller's permissions, never more: a viewer's request
# gets a read-only triage, and the ticket write is refused.
TOOL_GRANTS: dict[str, frozenset[str]] = {
    "viewer": frozenset({"read"}),
    "requester": frozenset({"read", "write"}),
    "approver": frozenset({"read"}),
    "admin": frozenset({"read", "write"}),
}

ROLES = tuple(ROLE_PERMISSIONS)


def has_permission(role: str | None, permission: str) -> bool:
    return permission in ROLE_PERMISSIONS.get(role or "", frozenset())


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""


ALLOW = Decision(True)


def can_execute(
    role: str | None,
    tool: str,
    side_effect: str,
    args: Mapping[str, Any],
    *,
    scope: Mapping[str, Any] | None = None,
) -> Decision:
    """May a run started by `role` call `tool` with `args`?

    `scope` holds trusted facts about the run, supplied by the platform, never
    by the model: the customer in the source request and, once looked up, that
    customer's domain. A call aimed at anything else is refused, which is what
    stops a prompt-injected model from reading or writing another customer's
    records.
    """
    if role not in TOOL_GRANTS:
        return Decision(False, f"unknown role {role!r}")
    if side_effect not in TOOL_GRANTS[role]:
        return Decision(False, f"role {role!r} may not run {side_effect} tool {tool!r}")
    scope = scope or {}
    customer = scope.get("customer_id")
    if customer and "customer_id" in args and args["customer_id"] != customer:
        return Decision(
            False, f"{tool} targets customer {args['customer_id']!r}, but this run is for {customer!r}"
        )
    domain = scope.get("domain")
    if domain and "domain" in args and args["domain"] != domain:
        return Decision(False, f"{tool} targets domain {args['domain']!r}, but the customer's is {domain!r}")
    return ALLOW


def may_approve(role: str | None, approver: str, requested_by: str | None) -> Decision:
    """Approval needs the approver permission and a second pair of eyes."""
    if not has_permission(role, "runs:approve"):
        return Decision(False, f"role {role!r} may not approve actions")
    if requested_by and approver == requested_by:
        return Decision(False, "the requester of a run cannot approve its actions")
    return ALLOW
