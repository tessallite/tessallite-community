"""Google Gemini adapter (google-genai SDK).

Supports two modes selected via ``config.google_mode`` on the
``LLMProviderConfig`` / ``LLMConfig`` record:

* ``"api_key"`` (default, also when absent) — uses the plain API key to
  reach ``generativelanguage.googleapis.com`` (AI Studio / prepaid
  billing).
* ``"vertex_ai"`` — uses Google Cloud Application Default Credentials
  (ADC) via the Vertex AI endpoint.  ``project`` and ``location``
  are read from ``config.google_project`` and ``config.google_location``
  (both required — Bug-5282: missing config raises ``ValueError``).
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from functools import lru_cache
from threading import Lock
from typing import AsyncGenerator

from shared.llm.adapter import (
    IncompleteResponse, LLMAdapter, MissingCredentials, ThinkingCallback, validate_provider_options,
)

_limits = json.loads(Path(__file__).with_name("google_limits.json").read_text(encoding="utf-8"))
_client_lock = Lock()

# Sentinel marking a drained synchronous stream. Using ``next(it, _STREAM_DONE)``
# rather than letting ``StopIteration`` propagate keeps the exhaustion signal
# marshallable across the ``asyncio.to_thread`` boundary (a raw StopIteration
# raised inside a thread/async generator turns into a RuntimeError).
_STREAM_DONE = object()


def _next_or_done(iterator):
    """Return the next item from ``iterator`` or ``_STREAM_DONE`` when drained.

    Runs the SDK's blocking ``next()`` (a network read) so it can be offloaded
    to a worker thread, keeping the event loop unblocked during streaming.
    """
    return next(iterator, _STREAM_DONE)


def _genai():
    """Lazy-import the optional google-genai SDK.

    The import is deferred so this module loads without the dep installed:
    the Vertex/ADC refusal path (LLM_ALLOW_SERVICE_ACCOUNT_AUTH=false) raises
    before any client is constructed, so callers must be able to reach that
    guard without the SDK present.
    """
    from google import genai as _g
    from google.genai import types as _t

    return _g, _t


def _client(config):
    validate_provider_options("google", getattr(config, "base_url", None), config.config or {})
    project = location = None
    mode = (config.config or {}).get("google_mode")
    if mode == "vertex_ai":
        # Defense in depth (cost-leak hardening): Vertex AI mode authenticates via
        # cloud service-account / OAuth (ADC), billing the deployment's GCP project
        # rather than a bring-your-own API key. Refuse it unless an operator opted
        # in, so a pre-existing/imported row can't be exploited even if the CRUD
        # guard was bypassed (model-service llm_config blocks creation/update).
        from shared.llm.sa_auth import service_account_auth_allowed
        if not service_account_auth_allowed():
            raise ValueError(
                "Vertex AI (service-account/OAuth) LLM auth is disabled on this "
                "deployment (LLM_ALLOW_SERVICE_ACCOUNT_AUTH=false). Use a "
                "bring-your-own API key instead."
            )
        # Bug-5282 — fail clearly when Vertex AI config is incomplete.
        # The previous hard-coded defaults ("tessallite-io" / "global") were
        # internal dev values that would silently fail on any other deployment.
        project = (config.config or {}).get("google_project")
        location = (config.config or {}).get("google_location")
        if not isinstance(project, str) or not project.strip():
            raise ValueError(
                "Vertex AI requires google_project. In Project configuration > LLM, "
                "select Vertex AI and enter your GCP Project ID."
            )
        if not isinstance(location, str) or not location.strip():
            raise ValueError(
                "Vertex AI requires google_location. In Project configuration > LLM, "
                "select Vertex AI and enter your region in Location."
            )
    elif not (config.api_key or "").strip():
        raise MissingCredentials("No API key configured for Google.")
    genai, _ = _genai()
    # Check operator policy before every lookup. Rotation, project, region and
    # timeout changes must never reuse a client with another credential or scope.
    with _client_lock:
        return _cached_client(genai.Client, None if project else config.api_key,
                              project, location, config.timeout_seconds)


@lru_cache(maxsize=_limits["cached_clients"])
def _cached_client(factory, key, project, location, timeout):
    _, types = _genai()
    options = types.HttpOptions(timeout=int(timeout * 1000))
    if project:
        return factory(vertexai=True, project=project, location=location, http_options=options)
    return factory(api_key=key, http_options=options)


def _generation_config(config, types, system, thoughts, response_json):
    kwargs = dict(system_instruction=system, max_output_tokens=config.max_tokens,
                  temperature=config.temperature)
    model = config.model_name.lower().split("/")[-1]
    thinking = {}
    # Without a limit of ours the model's own output and thinking defaults apply.
    if config.max_tokens is not None and model.startswith(tuple(_limits["thinking_models"])):
        # Thinking and answer share one ceiling. Preserve the output ceiling
        # already reserved by the caller's budget check, even without a callback.
        minimum = _limits["minimum_thinking_tokens"]
        if config.max_tokens <= minimum:
            raise ValueError("Increase the Google output limit to allow both thinking and an answer.")
        thinking["thinking_budget"] = min(
            _limits["maximum_thinking_tokens"], max(minimum, config.max_tokens // 2),
        )
    if thoughts or thinking:
        kwargs["thinking_config"] = types.ThinkingConfig(include_thoughts=thoughts, **thinking)
    if response_json:
        kwargs["response_mime_type"] = "application/json"
    return types.GenerateContentConfig(**kwargs)


def _truncated(candidates):
    reason = getattr(candidates[0], "finish_reason", None) if candidates else None
    return getattr(reason, "value", reason) == "MAX_TOKENS"


def _usage(meta, served_model) -> dict:
    """The provider's usage in the shared ``last_usage`` shape.

    ``prompt_token_count`` already includes the implicitly cached tokens
    (``cached_content_token_count``), which are billed at the cache rate.
    Thinking tokens (``thoughts_token_count``) are billed as output but are
    not part of ``candidates_token_count``.
    """
    recorded = {
        "input_tokens": int(getattr(meta, "prompt_token_count", 0) or 0),
        "output_tokens": (
            int(getattr(meta, "candidates_token_count", 0) or 0)
            + int(getattr(meta, "thoughts_token_count", 0) or 0)
        ),
        "cache_read_input_tokens": int(
            getattr(meta, "cached_content_token_count", 0) or 0
        ),
    }
    if isinstance(served_model, str) and served_model:
        recorded["served_model"] = served_model
    return recorded


class GoogleAdapter(LLMAdapter):
    supports_thinking: bool = True

    async def complete(
        self, system: str, user: str, on_thinking: ThinkingCallback = None,
        response_json: bool = False, cache_system_prefix: bool = False,
    ) -> str:
        # R1 (F1) — Gemini has no caller-placed cache breakpoint; it applies
        # implicit prefix caching automatically. Explicit no-op: accept the flag
        # so the shared adapter interface is uniform, but do not alter the
        # request. Documented no-op.
        _ = cache_system_prefix
        thinking, text = await asyncio.to_thread(
            self._complete_sync, system, user, on_thinking is not None,
            response_json,
        )
        if thinking and on_thinking:
            await on_thinking(thinking)
        return text

    def _complete_sync(
        self, system: str, user: str, include_thoughts: bool = False,
        response_json: bool = False,
    ) -> tuple[str, str]:
        self._begin_call()
        client = _client(self.config)
        _, types = _genai()
        config = _generation_config(self.config, types, system, include_thoughts, response_json)
        response = client.models.generate_content(
            model=self.config.model_name,
            contents=user,
            config=config,
        )
        meta = getattr(response, "usage_metadata", None)
        if meta:
            # Recorded before the answer is checked: a blocked or empty
            # response is still billed.
            self._record_usage(_usage(meta, getattr(response, "model_version", None)))

        thinking_parts: list[str] = []
        answer_parts: list[str] = []
        candidates = getattr(response, "candidates", None) or []
        if _truncated(candidates):
            raise IncompleteResponse()
        parts = (getattr(getattr(candidates[0], "content", None), "parts", None) or []
                 ) if candidates else []
        if parts:
            for part in parts:
                t = getattr(part, "text", "") or ""
                if getattr(part, "thought", False):
                    thinking_parts.append(t)
                elif t:
                    answer_parts.append(t)
        else:
            # fallback: use convenience .text property (no thinking separation)
            answer_parts.append(response.text or "")

        text = "".join(answer_parts)
        if not text:
            raise ValueError(
                "Google returned no answer text. Check the output and thinking limits."
            )
        return "".join(thinking_parts), text

    async def stream_complete(
        self, system: str, user: str, on_thinking: ThinkingCallback = None,
        response_json: bool = False, cache_system_prefix: bool = False,
    ) -> AsyncGenerator[str, None]:
        # R1 (F1) — documented no-op (implicit prefix caching); see ``complete``.
        _ = cache_system_prefix
        self._begin_call()
        client = await asyncio.to_thread(_client, self.config)
        _, types = _genai()
        config = _generation_config(self.config, types, system, on_thinking is not None, response_json)
        stream = await asyncio.to_thread(
            lambda: client.models.generate_content_stream(
                model=self.config.model_name,
                contents=user,
                config=config,
            )
        )
        usage: dict | None = None
        # Bug-6333: the google-genai stream is a SYNCHRONOUS generator; each
        # ``next()`` is a blocking network read. Iterating it with a plain
        # ``for`` on the event loop stalls the whole worker for every chunk.
        # Offload each step to a thread so the loop stays free between chunks.
        truncated = False
        iterator = iter(stream)
        try:
            while True:
                chunk = await asyncio.to_thread(_next_or_done, iterator)
                if chunk is _STREAM_DONE:
                    break
                # Usage is read before the chunk's text is yielded, so a
                # caller that stops reading at that text keeps it. The
                # metadata is cumulative: the latest chunk's is the call's.
                meta = getattr(chunk, "usage_metadata", None)
                if meta:
                    usage = _usage(meta, getattr(chunk, "model_version", None))
                candidates = getattr(chunk, "candidates", None) or []
                truncated |= _truncated(candidates)
                if candidates:
                    # Bug-11405: a chunk can carry a candidate whose content (or
                    # its parts) is None, e.g. a finish or safety chunk. It adds
                    # no text; its usage metadata is still read below.
                    content = getattr(candidates[0], "content", None)
                    for part in (getattr(content, "parts", None) or []):
                        t = getattr(part, "text", "") or ""
                        if getattr(part, "thought", False):
                            if t and on_thinking:
                                await on_thinking(t)
                        elif t:
                            yield t
                else:
                    text = getattr(chunk, "text", None) or ""
                    if text:
                        yield text
            if truncated:
                raise IncompleteResponse()
        finally:
            # Release the HTTP response when the caller stops reading early.
            # A worker thread still blocked in ``next()`` makes ``close``
            # raise; that read then ends at the request time-out.
            close = getattr(iterator, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:  # noqa: BLE001 — cleanup must not mask the cause
                    pass
            if usage is not None:
                self._record_usage(usage)
