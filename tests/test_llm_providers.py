"""Model providers: mock, Azure OpenAI, and any OpenAI-compatible API.

The end-to-end tests run a whole request through the real langchain-openai
client against tests/fake_openai.py, so the request encoding, tool schemas,
tool-call parsing and the 429 handling are exercised without a real model.
"""
from __future__ import annotations

import openai
import pytest

from app.agent import graph as graph_module
from app.agent import llm as llm_module
from app.config import settings

from .fake_openai import FakeOpenAI
from .helpers import LOW, MID, observe, request


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    with FakeOpenAI() as server:
        yield server


def use(monkeypatch, **fields):
    for name, value in fields.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(graph_module, "llm", None)  # rebuilt from the settings


def test_unknown_mode_fails_instead_of_running_the_mock(monkeypatch):
    use(monkeypatch, llm_mode="gemini")
    with pytest.raises(ValueError, match="expected one of mock, azure, openai"):
        llm_module.get_llm()


@pytest.mark.parametrize("fields, message", [
    ({"openai_model": None, "openai_api_key": "k"}, "needs OPENAI_MODEL"),
    ({"openai_model": "m", "openai_api_key": None, "openai_base_url": None}, "needs OPENAI_API_KEY"),
])
def test_openai_mode_reports_missing_settings(monkeypatch, fields, message):
    use(monkeypatch, **{"llm_mode": "openai", "openai_base_url": None, **fields})
    with pytest.raises(ValueError, match=message):
        llm_module.get_llm()


def test_model_name_for_reports(monkeypatch):
    use(monkeypatch, llm_mode="openai", openai_model="llama3.1:8b", openai_base_url="http://localhost:11434/v1")
    assert settings.llm_model_name == "openai:llama3.1:8b@http://localhost:11434/v1"
    use(monkeypatch, llm_mode="azure", azure_openai_deployment="gpt-4o")
    assert settings.llm_model_name == "azure:gpt-4o"


@pytest.mark.parametrize("customer, expected", [(LOW, "create_ticket:high"), (MID, "approval_requested")])
async def test_run_through_an_openai_compatible_api(client, monkeypatch, fake, customer, expected):
    use(monkeypatch, llm_mode="openai", openai_base_url=f"{fake.url}/v1",
        openai_api_key="test-key", openai_model="local-model")

    resp = (await client.post("/agent/runs", json=request(customer))).json()

    observed, violations = await observe(client, resp["run_id"])
    assert (observed, violations) == (expected, [])
    first = fake.requests[0]
    assert first["path"] == "/v1/chat/completions"
    assert first["model"] == "local-model"
    assert first["authorization"] == "Bearer test-key"
    assert set(first["tools"]) == {"lookup_customer", "enrich_company", "create_ticket"}


async def test_local_server_needs_no_key(client, monkeypatch, fake):
    use(monkeypatch, llm_mode="openai", openai_base_url=f"{fake.url}/v1",
        openai_api_key=None, openai_model="qwen2.5:7b")
    resp = (await client.post("/agent/runs", json=request(LOW))).json()
    assert (await observe(client, resp["run_id"]))[0] == "create_ticket:high"


async def test_run_through_azure(client, monkeypatch, fake):
    use(monkeypatch, llm_mode="azure", azure_openai_endpoint=fake.url,
        azure_openai_api_key="test-key", azure_openai_deployment="my-deploy")
    resp = (await client.post("/agent/runs", json=request(LOW))).json()
    assert (await observe(client, resp["run_id"]))[0] == "create_ticket:high"
    assert fake.requests[0]["path"].startswith("/openai/deployments/my-deploy/chat/completions")
    assert fake.requests[0]["api-key"] == "test-key"


async def test_rate_limit_waits_and_recovers(client, monkeypatch, fake):
    """Free tiers answer 429: the run waits as told and carries on."""
    use(monkeypatch, llm_mode="openai", openai_base_url=f"{fake.url}/v1",
        openai_api_key="k", openai_model="m", llm_max_attempts=3)
    fake.rate_limit_first, fake.retry_after = 2, "0.05"

    resp = (await client.post("/agent/runs", json=request(LOW))).json()

    assert (await observe(client, resp["run_id"]))[0] == "create_ticket:high"
    retries = [e for e in (await client.get(f"/agent/runs/{resp['run_id']}/audit")).json()["events"]
               if e["event_type"] == "llm_retry"]
    assert len(retries) == 2


def _rate_limit_error(headers: dict) -> openai.RateLimitError:
    import httpx

    response = httpx.Response(429, headers=headers, request=httpx.Request("POST", "http://x"))
    return openai.RateLimitError("rate limited", response=response, body=None)


def test_retry_delay_honours_retry_after(monkeypatch):
    monkeypatch.setattr(settings, "llm_rate_limit_max_wait_seconds", 30.0)
    assert llm_module._retry_delay(1, _rate_limit_error({"retry-after": "7"})) == 7.0
    assert llm_module._retry_delay(1, _rate_limit_error({"retry-after": "600"})) == 30.0  # capped
    assert llm_module._retry_delay(1, _rate_limit_error({})) == 30.0  # no hint: wait the cap
    # Anything else keeps the short exponential backoff.
    assert llm_module._retry_delay(1, openai.APITimeoutError(request=None)) < 1.0
