"""Google adapter: the configured time-out bounds every SDK request, and the
reported usage counts thinking tokens as output and cached prompt tokens."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

from shared.llm.adapter import LLMConfig
from shared.llm.providers import google as G


def _config(**config) -> LLMConfig:
    return LLMConfig(
        provider="google", display_name="t", base_url=None, api_key="k",
        model_name="gemini-2.5-flash", max_tokens=4096, temperature=0.0,
        timeout_seconds=45, config=config,
    )


def _fake_sdk(monkeypatch):
    clients: list[dict] = []
    types = NS(
        HttpOptions=lambda **kw: NS(**kw),
        GenerateContentConfig=lambda **kw: NS(**kw),
        ThinkingConfig=lambda **kw: NS(**kw),
    )
    genai = NS(Client=lambda **kw: clients.append(kw) or NS(**kw))
    monkeypatch.setattr(G, "_genai", lambda: (genai, types))
    return clients


def test_api_key_and_vertex_clients_carry_the_configured_timeout(monkeypatch):
    clients = _fake_sdk(monkeypatch)
    monkeypatch.setattr("shared.llm.sa_auth.service_account_auth_allowed", lambda: True)

    assert G._client(_config()) is G._client(_config())
    vertex = _config(google_mode="vertex_ai", google_project="p", google_location="l")
    assert G._client(vertex) is G._client(vertex)

    assert [c["http_options"].timeout for c in clients] == [45_000, 45_000]


@pytest.mark.parametrize(("settings", "field"), [
    ({"google_location": "region"}, "Project ID"),
    ({"google_project": "project"}, "Location"),
])
def test_incomplete_vertex_configuration_identifies_the_missing_field(monkeypatch, settings, field):
    clients = _fake_sdk(monkeypatch)
    monkeypatch.setattr("shared.llm.sa_auth.service_account_auth_allowed", lambda: True)

    with pytest.raises(ValueError, match=field):
        G._client(_config(google_mode="vertex_ai", **settings))
    assert not clients


def _meta():
    return NS(
        prompt_token_count=900, candidates_token_count=150,
        thoughts_token_count=3000, cached_content_token_count=600,
    )


def test_complete_usage_counts_thinking_and_cached_tokens(monkeypatch):
    _fake_sdk(monkeypatch)
    part = NS(text="answer", thought=False)
    response = NS(candidates=[NS(content=NS(parts=[part]))], usage_metadata=_meta())
    models = NS(generate_content=lambda **_kw: response)
    monkeypatch.setattr(G, "_client", lambda _cfg: NS(models=models))
    adapter = G.GoogleAdapter(_config())

    adapter._complete_sync("s", "u")

    assert adapter.last_usage == {
        "input_tokens": 900, "output_tokens": 3150, "cache_read_input_tokens": 600,
    }


def test_stream_usage_counts_thinking_and_early_stop_keeps_its_own_usage(monkeypatch):
    _fake_sdk(monkeypatch)
    closed: list[bool] = []
    second_call = NS(
        prompt_token_count=40, candidates_token_count=2,
        thoughts_token_count=5, cached_content_token_count=30,
    )

    def chunks(meta):
        try:
            yield NS(candidates=[NS(content=NS(parts=[NS(text="a", thought=False)]))],
                     usage_metadata=meta)
            yield NS(candidates=[NS(content=NS(parts=[NS(text="b", thought=False)]))],
                     usage_metadata=None)
        finally:
            closed.append(True)

    metas = iter([_meta(), second_call])
    models = NS(generate_content_stream=lambda **_kw: chunks(next(metas)))
    monkeypatch.setattr(G, "_client", lambda _cfg: NS(models=models))
    adapter = G.GoogleAdapter(_config())

    async def run():
        full = [t async for t in adapter.stream_complete("s", "u")]
        first_calls = adapter.take_billed_calls()
        stream = adapter.stream_complete("s", "u")
        first = await stream.__anext__()
        await stream.aclose()
        return full, first_calls, first, adapter.take_billed_calls()

    full, first_calls, first, second_calls = asyncio.run(run())
    assert full == ["a", "b"]
    assert [(c["input_tokens"], c["output_tokens"], c["cache_read_input_tokens"])
            for c in first_calls] == [(900, 3150, 600)]
    assert first == "a"
    # The early-stopped call keeps the usage its first chunk reported, and
    # never the previous call's.
    assert [(c["input_tokens"], c["output_tokens"], c["cache_read_input_tokens"])
            for c in second_calls] == [(40, 7, 30)]
    assert closed == [True, True]


@pytest.mark.parametrize("stream", [True, False])
def test_thinking_leaves_answer_space_and_reports_exhaustion(monkeypatch, stream):
    _fake_sdk(monkeypatch)
    cfg = _config()

    def generate(**kwargs):
        request = kwargs["config"]
        assert 0 < request.thinking_config.thinking_budget < request.max_output_tokens <= cfg.max_tokens
        return NS(candidates=[NS(content=None, finish_reason="MAX_TOKENS")], usage_metadata=_meta())

    models = NS(generate_content=generate, generate_content_stream=lambda **kw: iter([generate(**kw)]))
    monkeypatch.setattr(G, "_client", lambda _: NS(models=models))
    adapter = G.GoogleAdapter(cfg)

    async def call():
        if stream:
            return [chunk async for chunk in adapter.stream_complete("s", "u")]
        return await adapter.complete("s", "u")

    with pytest.raises(ValueError, match="Incomplete.*token limit"):
        asyncio.run(call())
    assert adapter.last_usage["output_tokens"] == 3150
