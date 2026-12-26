"""Every billed provider call is recorded once, with its cached-input subset,
however the call ends: answered, refused, empty, retried, or a stream the
caller closed early (Bug-13565, Bug-17434, Bug-17437)."""
from __future__ import annotations

import json
import uuid

import httpx
import pytest

from shared.llm import adapter as adapter_module
from shared.llm.adapter import LLMAdapter, LLMConfig, RetryingAdapter
from shared.llm.providers.anthropic import AnthropicAdapter
from shared.llm.providers.openai_compat import OpenAICompatibleAdapter

# Captured before any test patches httpx, so a test that serves more than one
# response builds each fake client on the real one, never on an earlier fake.
_REAL_ASYNC_CLIENT = httpx.AsyncClient


_CONFIG_ID = uuid.uuid4()


def _cfg(provider: str, model: str = "m") -> LLMConfig:
    return LLMConfig(
        provider=provider, display_name=provider, base_url=f"https://api.{provider}.test/v1",
        api_key="key", model_name=model, max_tokens=64, temperature=0.0,
        timeout_seconds=60, config={}, config_id=_CONFIG_ID,
    )


def _serve(monkeypatch, response: httpx.Response) -> None:
    def _factory(*_args, **kwargs):
        kwargs.pop("timeout", None)
        return _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(lambda _req: response), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _factory)


def _sse(*events: dict) -> httpx.Response:
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
    return httpx.Response(200, content=body.encode(), headers={"Content-Type": "text/event-stream"})


def _anthropic_snapshot(monkeypatch) -> None:
    monkeypatch.setattr(
        "shared.llm.providers.anthropic.system_snapshot_get",
        lambda key: {"anthropic": "https://api.anthropic.test"} if "endpoints" in key
        else ("2023-06-01" if key == "llm.anthropic_api_version" else None),
    )


@pytest.mark.parametrize("usage, cached", [
    # OpenAI: the cached subset is in prompt_tokens_details.
    ({"prompt_tokens": 10000, "completion_tokens": 1000,
      "prompt_tokens_details": {"cached_tokens": 8000}}, 8000),
    # DeepSeek reports the same cache hits in both fields: never added.
    ({"prompt_tokens": 10000, "completion_tokens": 1000, "prompt_cache_hit_tokens": 8000,
      "prompt_cache_miss_tokens": 2000, "prompt_tokens_details": {"cached_tokens": 8000}}, 8000),
    ({"prompt_tokens": 10000, "completion_tokens": 1000, "prompt_cache_hit_tokens": 8000,
      "prompt_cache_miss_tokens": 2000}, 8000),
    # No cache metadata: no cached subset is invented.
    ({"prompt_tokens": 10000, "completion_tokens": 1000}, None),
])
@pytest.mark.asyncio
async def test_openai_compatible_usage_keeps_totals_and_the_cached_subset(monkeypatch, usage, cached):
    _serve(monkeypatch, httpx.Response(200, json={
        "model": "gpt-4o-2024-08-06",
        "choices": [{"message": {"content": "ok"}}], "usage": usage,
    }))
    llm = OpenAICompatibleAdapter(_cfg("openai", "gpt-4o"))

    assert await llm.complete("s", "u") == "ok"

    expected = {"input_tokens": 10000, "output_tokens": 1000, "served_model": "gpt-4o-2024-08-06"}
    if cached is not None:
        expected["cache_read_input_tokens"] = cached
    assert llm.last_usage == expected
    assert llm.take_billed_calls() == [
        {**expected, "provider": "openai", "model": "gpt-4o", "llm_config_id": _CONFIG_ID},
    ]
    assert llm.take_billed_calls() == []


@pytest.mark.asyncio
async def test_openai_compatible_stream_records_the_terminal_usage(monkeypatch):
    _serve(monkeypatch, _sse(
        {"choices": [{"delta": {"content": "a"}}]},
        {"model": "gpt-4o-2024-08-06", "choices": [], "usage": {
            "prompt_tokens": 10000, "completion_tokens": 1000,
            "prompt_tokens_details": {"cached_tokens": 8000}}},
    ))
    llm = OpenAICompatibleAdapter(_cfg("openai", "gpt-4o"))

    assert [t async for t in llm.stream_complete("s", "u")] == ["a"]

    [call] = llm.take_billed_calls()
    assert (call["input_tokens"], call["output_tokens"], call["cache_read_input_tokens"]) == (
        10000, 1000, 8000,
    )


@pytest.mark.asyncio
async def test_empty_and_refused_answers_are_still_billed(monkeypatch):
    _serve(monkeypatch, httpx.Response(200, json={
        "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 64},
    }))
    llm = OpenAICompatibleAdapter(_cfg("deepseek"))
    with pytest.raises(ValueError):
        await llm.complete("s", "u")
    assert [(c["input_tokens"], c["output_tokens"]) for c in llm.take_billed_calls()] == [(50, 64)]

    _anthropic_snapshot(monkeypatch)
    _serve(monkeypatch, httpx.Response(200, json={
        "content": [], "stop_reason": "refusal",
        "usage": {"input_tokens": 1000, "cache_read_input_tokens": 6000,
                  "cache_creation_input_tokens": 0, "output_tokens": 100},
    }))
    claude = AnthropicAdapter(_cfg("anthropic", "claude-sonnet-4-5"))
    with pytest.raises(RuntimeError, match="declined"):
        await claude.complete("s", "u")
    [call] = claude.take_billed_calls()
    assert (call["input_tokens"], call["cache_read_input_tokens"], call["output_tokens"]) == (
        7000, 6000, 100,
    )


class _BilledThenFails(LLMAdapter):
    """Reports usage on every attempt; the first attempt then fails."""

    def __init__(self) -> None:
        super().__init__(_cfg("openai", "gpt-4o"))
        self.attempts = 0

    async def complete(self, system, user, on_thinking=None, response_json=False,
                       cache_system_prefix=False):
        self._begin_call()
        self.attempts += 1
        self._record_usage({"input_tokens": 100 * self.attempts, "output_tokens": 10})
        if self.attempts == 1:
            raise ConnectionError("connection reset")
        return "ok"

    async def stream_complete(self, *args, **kwargs):  # pragma: no cover - unused
        yield ""


@pytest.mark.asyncio
async def test_retry_counts_every_billed_attempt_exactly_once(monkeypatch):
    monkeypatch.setattr(adapter_module, "_RETRY_BACKOFF_BASE", 0.0)
    retrying = RetryingAdapter(_BilledThenFails())

    assert await retrying.complete("s", "u") == "ok"

    assert [c["input_tokens"] for c in retrying.take_billed_calls()] == [100, 200]
    assert retrying.take_billed_calls() == []


@pytest.mark.asyncio
async def test_stream_closed_early_keeps_the_usage_already_reported(monkeypatch):
    _anthropic_snapshot(monkeypatch)
    _serve(monkeypatch, _sse(
        {"type": "message_start", "message": {"model": "claude-sonnet-4-5-20250929", "usage": {
            "input_tokens": 30, "cache_read_input_tokens": 70, "output_tokens": 1}}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "first"}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "second"}},
        {"type": "message_delta", "usage": {"output_tokens": 40}},
    ))
    retrying = RetryingAdapter(AnthropicAdapter(_cfg("anthropic", "claude-sonnet-4-5")))

    stream = retrying.stream_complete("s", "u")
    assert await stream.__anext__() == "first"
    await stream.aclose()

    [call] = retrying.take_billed_calls()
    assert (call["input_tokens"], call["cache_read_input_tokens"], call["output_tokens"]) == (
        100, 70, 1,
    )
    assert call["served_model"] == "claude-sonnet-4-5-20250929"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 502, 503, None])
@pytest.mark.parametrize("provider", ["openai", "anthropic"])
async def test_transient_provider_failures_retry_before_answer(monkeypatch, provider, status):
    _anthropic_snapshot(monkeypatch)
    monkeypatch.setattr(adapter_module, "_RETRY_BACKOFF_BASE", 0)
    attempts = []

    def respond(request):
        attempts.append(request)
        if len(attempts) == 1:
            if status is None:
                raise httpx.ReadTimeout("", request=request)
            return httpx.Response(status, json={"error": {"message": "busy"}})
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}],
            "content": [{"type": "text", "text": "ok"}],
        })

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _REAL_ASYNC_CLIENT(
        transport=httpx.MockTransport(respond), **kw))
    cls = AnthropicAdapter if provider == "anthropic" else OpenAICompatibleAdapter
    assert await RetryingAdapter(cls(_cfg(provider))).complete("s", "u") == "ok"
    assert len(attempts) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "anthropic"])
async def test_cut_answers_never_complete_even_when_usage_arrives_last(monkeypatch, provider):
    _anthropic_snapshot(monkeypatch)
    cls = AnthropicAdapter if provider == "anthropic" else OpenAICompatibleAdapter
    adapter = cls(_cfg(provider))
    _serve(monkeypatch, httpx.Response(200, json={
        "choices": [{"message": {"content": "partial"}, "finish_reason": "length"}],
        "content": [{"type": "text", "text": "partial"}], "stop_reason": "max_tokens",
    }))
    with pytest.raises(adapter_module.IncompleteResponse):
        await adapter.complete("s", "u")
    _serve(monkeypatch, _sse(
        {"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
        {"type": "message_delta", "delta": {"stop_reason": "max_tokens"},
         "usage": {"output_tokens": 7}, "choices": [{"finish_reason": "length"}]},
        {"usage": {"completion_tokens": 7}},
    ))
    with pytest.raises(adapter_module.IncompleteResponse):
        [token async for token in adapter.stream_complete("s", "u")]
    assert adapter.last_usage["output_tokens"] == 7


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "expected"), [(401, "rejected access"), (503, "exhausted retries")])
async def test_connection_test_classifies_terminal_provider_errors(monkeypatch, status, expected):
    monkeypatch.setattr(adapter_module, "_RETRY_BACKOFF_BASE", 0)
    _serve(monkeypatch, httpx.Response(status, json={"error": {"message": "private provider detail"}}))
    result = await OpenAICompatibleAdapter(_cfg("openai")).test()
    assert not result["ok"] and expected in result["error"]
    assert "private provider detail" not in result["error"]
