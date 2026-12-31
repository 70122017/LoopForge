"""No provider credentials or network. Exercise HTTP retry and usage accounting."""

import json

import httpx
import pytest

from packages.adapters.llm_classifier_adapter import LLMClassifierAdapter
from packages.adapters.protocol import AdapterRequest
from packages.loop_core.budget import ResourceBudgetExhausted
from packages.loop_core.llm_client import LLMClient, LLMConfig, LLMProviderError, LLMUsageError


def answer(usage):
    return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": usage})


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 422])
async def test_permanent_http_error_no_retry_or_provider_details(status, monkeypatch):
    client = LLMClient(LLMConfig(api_base="https://offline.invalid/private"))
    client.before_retry = lambda _: pytest.fail("unexpected retry")

    def fail(_):
        return httpx.Response(status, json={"error": "private"})

    monkeypatch.setattr("packages.loop_core.llm_client.asyncio.sleep", client.before_retry)
    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client._client:
        with pytest.raises(LLMProviderError, match=f"HTTP {status}") as exc:
            await client.chat([])
    assert "private" not in str(exc.value)


@pytest.mark.asyncio
async def test_retry_rechecks_token_cap_and_counts_transient_attempts(monkeypatch):
    client = LLMClient(LLMConfig())
    client.require_usage = True
    calls = []
    retries = []
    client.before_retry = retries.append
    client.remaining_tokens = iter([100, 8, 7, 0]).__next__

    def respond(request):
        calls.append(json.loads(request.content)["max_tokens"])
        if len(calls) < 3:
            return httpx.Response(429 if len(calls) == 1 else 503)
        return answer({"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7})

    async def no_wait(_):
        pass

    monkeypatch.setattr("packages.loop_core.llm_client.asyncio.sleep", no_wait)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client._client:
        result = await client.chat([], max_tokens=50, tag="target")
        with pytest.raises(ResourceBudgetExhausted, match="max_tokens"):
            await client.chat([])
    assert calls == [50, 8, 7] and retries == ["target", "target"]
    assert result.usage.total_tokens == client.total_usage.total_tokens == 7


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage",
    [
        None,
        {},
        {"prompt_tokens": 5},
        {"completion_tokens": 2},
        {"prompt_tokens": 0, "completion_tokens": 0},
        {"prompt_tokens": True, "completion_tokens": 1},
        {"prompt_tokens": 5, "completion_tokens": -1},
        {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 6},
    ],
)
async def test_unaccounted_tokens_stop_budgeted_run(usage):
    client = LLMClient(LLMConfig())
    client.require_usage = True
    transport = httpx.MockTransport(lambda _: answer(usage))
    async with httpx.AsyncClient(transport=transport) as client._client:
        with pytest.raises(LLMUsageError, match="usage"):
            await client.chat([])


@pytest.mark.asyncio
async def test_optional_usage_is_missing_not_zero():
    adapter = LLMClassifierAdapter(LLMConfig())
    transport = httpx.MockTransport(lambda _: answer(None))
    async with httpx.AsyncClient(transport=transport) as adapter.llm._client:
        result = await adapter.execute(AdapterRequest("r", "q", "prompt", "test", {}))
    assert result.answer == "ok" and result.usage is None
    assert not adapter.llm.total_usage.reported
