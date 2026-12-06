"""Unit tests for tool contracts, the registry, routing, idempotency keys and
executor error handling. No database, no network."""
from __future__ import annotations

import asyncio

import pytest
from langchain_core.messages import AIMessage
from langgraph.graph import END

from app.agent import executor, registry
from app.agent.contracts import CompanyProfile, LookupCustomerInput
from app.agent.graph import route_after_agent
from app.agent.tools import ToolContext
from app.idempotency import action_key

CTX = ToolContext(run_id="00000000-0000-0000-0000-000000000001", external_id="sr-1", role="requester")

GOOD_TICKET = {
    "customer_id": "C-1001",
    "subject": "Cannot log in",
    "description": "500 on login",
    "priority": "urgent",
    "estimated_value": 50_000.0,
}


# ---- Structured inputs ----------------------------------------------------
@pytest.mark.parametrize(
    "bad_args, field",
    [
        ({**GOOD_TICKET, "priority": "critical"}, "priority"),
        ({**GOOD_TICKET, "estimated_value": -1}, "estimated_value"),
        ({**GOOD_TICKET, "subject": ""}, "subject"),
        ({**GOOD_TICKET, "customer_id": "C-1; DROP TABLE tickets"}, "customer_id"),
        ({**GOOD_TICKET, "assignee": "attacker@evil.test"}, "assignee"),
        ({k: v for k, v in GOOD_TICKET.items() if k != "priority"}, "priority"),
    ],
)
def test_create_ticket_rejects_bad_args_before_execution(bad_args, field):
    spec, result = executor.validate("create_ticket", bad_args)
    assert spec is not None
    assert result.status == "error"
    assert result.error_code == "invalid_input"
    assert result.retryable is False
    assert field in result.error


def test_valid_args_pass_validation():
    _, validated = executor.validate("create_ticket", GOOD_TICKET)
    assert validated.priority == "urgent"


@pytest.mark.parametrize("domain", ["", "acme", "acme.io/../../etc", "ACME IO", "a" * 300 + ".io"])
def test_enrich_rejects_bad_domain(domain):
    _, result = executor.validate("enrich_company", {"domain": domain})
    assert result.error_code == "invalid_input"


def test_unknown_tool_is_rejected():
    spec, result = executor.validate("delete_all_tickets", {})
    assert spec is None
    assert result.error_code == "unknown_tool"


# ---- Registry and responsibilities ----------------------------------------
def test_every_bound_tool_has_a_registry_entry():
    bound = {t.name for t in registry.langchain_tools()}
    assert bound == set(registry.REGISTRY)


def test_write_tools_declare_owner_risk_timeout_and_approval():
    for spec in registry.REGISTRY.values():
        assert spec.owner and spec.timeout_s > 0
        if spec.side_effect == "write":
            assert spec.risk == "high"
            assert spec.approval is not None


def _with_value(value):
    return ToolContext(run_id=CTX.run_id, external_id="sr-1", role="requester",
                       facts={"estimated_account_value": value})


def test_ticket_approval_policy_uses_threshold():
    spec = registry.get("create_ticket")
    _, high = executor.validate("create_ticket", GOOD_TICKET)
    _, low = executor.validate("create_ticket", {**GOOD_TICKET, "estimated_value": 100.0})
    assert spec.approval_reason(high, _with_value(50_000.0)) is not None
    assert spec.approval_reason(low, _with_value(100.0)) is None


def test_approval_uses_the_enriched_value_not_the_models_claim():
    """A model that understates the value cannot skip the human gate."""
    spec = registry.get("create_ticket")
    _, lowballed = executor.validate("create_ticket", {**GOOD_TICKET, "estimated_value": 1.0})
    assert spec.approval_reason(lowballed, _with_value(50_000.0)) is not None


def test_unverified_value_requires_approval():
    spec = registry.get("create_ticket")
    _, low = executor.validate("create_ticket", {**GOOD_TICKET, "estimated_value": 1.0})
    assert spec.approval_reason(low, CTX) == "account value not verified by enrichment"
    assert spec.approval_reason(low, None) is not None


def _ai(*names):
    return {"messages": [AIMessage(content="", tool_calls=[
        {"name": n, "args": {}, "id": f"c{i}", "type": "tool_call"} for i, n in enumerate(names)
    ])]}


@pytest.mark.parametrize(
    "names, expected",
    [
        (("lookup_customer",), "tools"),
        (("lookup_customer", "enrich_company"), "tools"),
        (("create_ticket",), "approval"),
        (("lookup_customer", "create_ticket"), "approval"),  # mixed step -> stricter path
        (("drop_database",), "approval"),                     # unknown -> stricter path
    ],
)
def test_routing_reads_the_registry(names, expected):
    assert route_after_agent(_ai(*names)) == expected


def test_no_tool_calls_ends_the_run():
    assert route_after_agent({"messages": [AIMessage(content="done")]}) == END


# ---- Idempotency keys ------------------------------------------------------
def test_action_key_is_deterministic_and_scoped():
    assert action_key("create_ticket", "sr-1") == action_key("create_ticket", "sr-1")
    assert action_key("create_ticket", "sr-1") != action_key("create_ticket", "sr-2")
    assert action_key("create_ticket", "sr-1") != action_key("close_ticket", "sr-1")
    assert len(action_key("create_ticket", "x" * 500)) <= 100


def test_action_key_requires_external_id():
    with pytest.raises(ValueError):
        action_key("create_ticket", "")


# ---- Executor error envelope -----------------------------------------------
def _spec(impl, timeout_s=1.0, output=None):
    return registry.ToolSpec(
        name="probe", description="test", input_model=LookupCustomerInput, impl=impl,
        side_effect="read", risk="low", owner="test", timeout_s=timeout_s,
    )


async def test_timeout_is_enforced_and_retryable():
    async def slow(args, ctx):
        await asyncio.sleep(5)

    result = await executor.run(_spec(slow, timeout_s=0.05), LookupCustomerInput(customer_id="C-1"), CTX)
    assert result.error_code == "timeout"
    assert result.retryable is True


async def test_not_found_is_not_retryable():
    result = await executor.execute("lookup_customer", {"customer_id": "C-9999"}, CTX)
    assert result.status == "error"
    assert result.error_code == "not_found"
    assert result.retryable is False


async def test_off_contract_output_is_caught():
    async def bad(args, ctx):
        return CompanyProfile(domain="x.io", estimated_account_value=-5)  # violates ge=0

    result = await executor.run(_spec(bad), LookupCustomerInput(customer_id="C-1"), CTX)
    assert result.error_code == "internal"
    assert "contract" in result.error


async def test_successful_read_returns_ok_envelope():
    result = await executor.execute("enrich_company", {"domain": "acme.io"}, CTX)
    assert result.status == "ok"
    assert result.data["estimated_account_value"] == 50_000.0
