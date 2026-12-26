"""Bug-10076 — a provider stream that goes silent is bounded.

Live case: the narrator opened a stream, emitted nothing for 68 s and the
user gave up; nothing on the server side bounded the silence because the
provider timeout covers only the connection and the retry gate only acts
on exceptions.

Guard: the retrying adapter enforces an idle timeout between tokens —
retried before the first token, surfaced after it. Tier: T1.
"""
from __future__ import annotations

import asyncio
from typing import AsyncGenerator

import pytest

from shared.llm import adapter as A
from shared.llm.adapter import LLMAdapter, LLMConfig, RetryingAdapter


def _config() -> LLMConfig:
    return LLMConfig(
        provider="openai", display_name="t", base_url=None, api_key="k",
        model_name="m", max_tokens=10, temperature=0.0, timeout_seconds=5,
    )


class _SilentAfter(LLMAdapter):
    """Yields ``tokens`` then hangs for ``hang`` seconds."""

    def __init__(self, tokens: list[str], hang: float) -> None:
        super().__init__(_config())
        self._tokens = tokens
        self._hang = hang
        self.attempts = 0

    async def complete(self, system, user, on_thinking=None, response_json=False,
                       cache_system_prefix=False):  # pragma: no cover - unused
        return ""

    async def stream_complete(
        self, system, user, on_thinking=None, response_json=False,
        cache_system_prefix=False,
    ) -> AsyncGenerator[str, None]:
        self.attempts += 1
        for t in self._tokens:
            yield t
        await asyncio.sleep(self._hang)
        yield "late"

    async def test(self):  # pragma: no cover - unused
        return {}


@pytest.mark.asyncio
async def test_silence_before_the_first_token_is_retried_then_fails(monkeypatch):
    monkeypatch.setattr(A, "_RETRY_BACKOFF_BASE", 0.0)
    primary = _SilentAfter(tokens=[], hang=5.0)
    adapter = RetryingAdapter(primary, stream_idle_timeout=0.05)

    with pytest.raises(TimeoutError, match="produced no token for 0.05s"):
        async for _ in adapter.stream_complete("s", "u"):
            pass

    assert primary.attempts == A._RETRY_MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_silence_after_a_token_surfaces_without_a_retry():
    primary = _SilentAfter(tokens=["first"], hang=5.0)
    adapter = RetryingAdapter(primary, stream_idle_timeout=0.05)
    received: list[str] = []

    with pytest.raises(TimeoutError):
        async for token in adapter.stream_complete("s", "u"):
            received.append(token)

    assert received == ["first"]
    assert primary.attempts == 1


@pytest.mark.asyncio
async def test_a_stream_that_keeps_producing_tokens_is_untouched():
    primary = _SilentAfter(tokens=["a", "b", "c"], hang=0.0)
    adapter = RetryingAdapter(primary, stream_idle_timeout=0.5)

    tokens = [t async for t in adapter.stream_complete("s", "u")]

    assert tokens == ["a", "b", "c", "late"]
    assert primary.attempts == 1


def test_the_default_idle_timeout_comes_from_platform_settings(monkeypatch):
    from shared.config.settings import Settings

    monkeypatch.setattr(
        A, "_default_stream_idle_timeout",
        lambda: Settings(LLM_STREAM_IDLE_TIMEOUT_SECONDS=12).LLM_STREAM_IDLE_TIMEOUT_SECONDS,
    )
    adapter = RetryingAdapter(_SilentAfter(tokens=[], hang=0.0))
    assert adapter._stream_idle_timeout == 12.0
