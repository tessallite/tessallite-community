"""Bug-11405: a streamed Google chunk whose candidate has no content or no
parts (a finish or safety chunk) adds no text and does not crash; its usage
metadata is still recorded."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("google.genai")

from shared.llm.adapter import LLMConfig
from shared.llm.providers import google as G


def _chunks():
    text = NS(candidates=[NS(content=NS(parts=[NS(text="Hello", thought=False)]))], usage_metadata=None)
    no_parts = NS(candidates=[NS(content=NS(parts=None), finish_reason="STOP")], usage_metadata=None)
    no_content = NS(candidates=[NS(content=None, finish_reason="STOP")],
                    usage_metadata=NS(prompt_token_count=7, candidates_token_count=3))
    return [text, no_parts, no_content]


def test_chunks_without_content_are_skipped_and_usage_kept(monkeypatch):
    models = NS(generate_content_stream=lambda **_k: iter(_chunks()))
    monkeypatch.setattr(G, "_client", lambda _cfg: NS(models=models))
    adapter = G.GoogleAdapter(LLMConfig(
        provider="google", display_name="t", base_url=None, api_key="k",
        model_name="m", max_tokens=10, temperature=0.0, timeout_seconds=5,
    ))

    async def collect():
        return [t async for t in adapter.stream_complete("s", "u")]

    assert asyncio.run(collect()) == ["Hello"]
    assert adapter.last_usage == {
        "input_tokens": 7, "output_tokens": 3, "cache_read_input_tokens": 0,
    }
