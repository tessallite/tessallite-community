"""OpenAI-compatible adapter — handles OpenAI, DeepSeek, GLM, and Ollama."""
from __future__ import annotations

import json
import logging
import time
from typing import AsyncGenerator

import httpx

from shared.config.bootstrap import system_snapshot_get
from shared.llm.adapter import IncompleteResponse, ProviderHTTPError, LLMAdapter, provider_error_detail

logger = logging.getLogger(__name__)

# R5 (F6) — providers whose /chat/completions endpoint accepts the OpenAI
# ``response_format: {"type": "json_object"}`` structured-output field. Ollama
# and unknown OpenAI-compatible endpoints are excluded: they may reject the
# field with a 400, so for them the JSON-in-text parser stays the (documented)
# path rather than risking a broken request. json_object mode guarantees valid
# JSON, eliminating the dominant parse-failure class (markdown fences / prose).
_JSON_OBJECT_PROVIDERS = frozenset({"openai", "deepseek", "glm"})


def _glm_jwt(api_key: str) -> str:
    """Zhipu GLM keys are ``{kid}.{secret}``; the API expects a signed JWT."""
    import jwt as pyjwt

    kid, secret = api_key.split(".", 1)
    now = int(time.time())
    payload = {"api_key": kid, "exp": now + 3600, "timestamp": now}
    return pyjwt.encode(
        payload,
        secret,
        algorithm="HS256",
        headers={"alg": "HS256", "sign_type": "SIGN"},
    )


def _usage(usage: dict, served_model: str | None) -> dict:
    """The provider's ``usage`` object in the shared ``last_usage`` shape.

    ``prompt_tokens`` already counts the cached prompt tokens and
    ``completion_tokens`` already counts reasoning tokens, so both are kept
    as reported. The cached subset is ``prompt_tokens_details.cached_tokens``
    (OpenAI) or ``prompt_cache_hit_tokens`` (DeepSeek); DeepSeek can send
    both for the same tokens, so they are never added together. Cache
    metadata the provider did not send is left out rather than set to 0.
    """
    recorded = {
        "input_tokens": int(usage.get("prompt_tokens") or 0),
        "output_tokens": int(usage.get("completion_tokens") or 0),
    }
    details = usage.get("prompt_tokens_details") or {}
    cached = [
        int(value) for value in (
            details.get("cached_tokens"), usage.get("prompt_cache_hit_tokens"),
        ) if value is not None
    ]
    if cached:
        recorded["cache_read_input_tokens"] = max(cached)
    if served_model:
        recorded["served_model"] = served_model
    return recorded


class OpenAICompatibleAdapter(LLMAdapter):
    def _base_url(self) -> str:
        if self.config.base_url:
            return self.config.base_url.rstrip("/")
        endpoints = system_snapshot_get("llm.provider_endpoints") or {}
        url = endpoints.get(self.config.provider) or endpoints.get("openai")
        return str(url).rstrip("/")

    def _auth_token(self) -> str | None:
        if not self.config.api_key:
            return None
        if self.config.provider == "glm" and "." in self.config.api_key:
            base = self._base_url()
            if "api.z.ai" not in base:
                try:
                    return _glm_jwt(self.config.api_key)
                except Exception:
                    logger.warning("GLM JWT generation failed; falling back to raw key")
        return self.config.api_key

    def _headers(self) -> dict[str, str]:
        h: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept-Language": "en-US,en",
        }
        token = self._auth_token()
        if token:
            h["Authorization"] = f"Bearer {token}"
        return h

    def _maybe_json_mode(
        self, payload: dict, system: str, user: str, response_json: bool
    ) -> None:
        """Set ``response_format: json_object`` in-place when R5 JSON mode is
        requested and the provider supports it.

        OpenAI's json_object mode 400s unless the literal token "json" appears
        somewhere in the messages; the planner tool-spec preamble always says
        "respond with exactly one JSON object", but guard defensively so a
        future caller cannot trip the 400 — if neither message mentions json,
        skip the field and let the JSON-in-text parser handle the response.
        """
        if not response_json:
            return
        if self.config.provider not in _JSON_OBJECT_PROVIDERS:
            return
        if "json" not in system.lower() and "json" not in user.lower():
            logger.debug(
                "response_json requested but prompt lacks 'json'; skipping "
                "json_object mode for %s to avoid a 400.", self.config.provider,
            )
            return
        payload["response_format"] = {"type": "json_object"}

    async def complete(
        self, system: str, user: str, on_thinking=None, response_json: bool = False,
        cache_system_prefix: bool = False,
    ) -> str:
        # R1 (F1) — OpenAI-compatible endpoints apply implicit prefix caching
        # (or none) with no caller-placed breakpoint. Explicit no-op: accept the
        # flag for interface uniformity without altering the request. Byte-stable
        # section ordering (Lane B) is what feeds any implicit cache here.
        _ = cache_system_prefix
        self._begin_call()
        payload = {
            "model": self.config.model_name,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": self.config.temperature,
        }
        if self.config.max_tokens is not None:
            payload["max_tokens"] = self.config.max_tokens
        self._maybe_json_mode(payload, system, user, response_json)
        url = f"{self._base_url()}/chat/completions"
        async with httpx.AsyncClient(timeout=self.config.timeout_seconds) as client:
            resp = await client.post(url, headers=self._headers(), json=payload)
            if resp.status_code == 400 and "response_format" in payload:
                # R5 fail-open: some models on supported providers reject
                # json_object mode (e.g. deepseek-reasoner). A hard 400 here
                # would fail the whole turn — strictly worse than the parse-
                # failure class json mode prevents. Retry once WITHOUT the
                # field and fall back to the documented JSON-in-text parser.
                logger.warning(
                    "%s/%s returned 400 with response_format json_object set; "
                    "retrying once without it to rule out a json-mode "
                    "rejection — falling back to JSON-in-text parsing for "
                    "this call. If the retry also fails, the 400 was "
                    "unrelated to json mode and its detail is raised.",
                    self.config.provider, self.config.model_name,
                )
                payload.pop("response_format", None)
                resp = await client.post(url, headers=self._headers(), json=payload)
            if resp.status_code >= 400:
                detail = provider_error_detail(resp)
                raise ProviderHTTPError(
                    resp.status_code,
                    f"{self.config.provider}/{self.config.model_name} "
                    f"returned {resp.status_code}: {detail}"
                )
            data = resp.json()
            usage = data.get("usage")
            if usage:
                # Recorded before the response is checked: the provider
                # bills the call even when its answer is unusable.
                self._record_usage(_usage(usage, data.get("model")))
            if data["choices"][0].get("finish_reason") == "length":
                raise IncompleteResponse()
            msg = data["choices"][0]["message"]
            content = msg.get("content") or ""
            if not content:
                content = msg.get("reasoning_content") or ""
            if not content:
                finish_reason = data["choices"][0].get("finish_reason", "unknown")
                raise ValueError(
                    f"LLM returned empty content (finish_reason={finish_reason!r})."
                )
            return content

    async def stream_complete(
        self, system: str, user: str, on_thinking=None, response_json: bool = False,
        cache_system_prefix: bool = False,
    ) -> AsyncGenerator[str, None]:
        # R1 (F1) — documented no-op (implicit prefix caching); see ``complete``.
        _ = cache_system_prefix
        self._begin_call()
        payload = {
            "model": self.config.model_name,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": self.config.temperature,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if self.config.max_tokens is not None:
            payload["max_tokens"] = self.config.max_tokens
        self._maybe_json_mode(payload, system, user, response_json)
        url = f"{self._base_url()}/chat/completions"
        truncated = False
        usage: dict | None = None
        try:
            async with httpx.AsyncClient(timeout=self.config.timeout_seconds) as client:
                # R5 fail-open: at most two attempts — the second only when the
                # first is a 400 with json_object mode set (some models, e.g.
                # deepseek-reasoner, reject response_format). No answer token has
                # been emitted at that point, so the retry cannot duplicate output.
                for attempt in (1, 2):
                    async with client.stream(
                        "POST", url, headers=self._headers(), json=payload
                    ) as resp:
                        if (
                            resp.status_code == 400
                            and "response_format" in payload
                            and attempt == 1
                        ):
                            await resp.aread()
                            logger.warning(
                                "%s/%s returned 400 with response_format "
                                "json_object set on stream; retrying once without "
                                "it to rule out a json-mode rejection — falling "
                                "back to JSON-in-text parsing for this call. If "
                                "the retry also fails, the 400 was unrelated to "
                                "json mode and is raised.",
                                self.config.provider, self.config.model_name,
                            )
                            payload.pop("response_format", None)
                            continue
                        if resp.status_code >= 400:
                            await resp.aread()
                            raise ProviderHTTPError(
                                resp.status_code,
                                f"{self.config.provider}/{self.config.model_name} returned {resp.status_code}"
                            )
                        async for line in resp.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            raw = line[5:].strip()
                            if not raw or raw == "[DONE]":
                                continue
                            try:
                                chunk = json.loads(raw)
                            except json.JSONDecodeError:
                                continue
                            if chunk.get("usage"):
                                usage = _usage(chunk["usage"], chunk.get("model"))
                            choices = chunk.get("choices") or []
                            for choice in choices:
                                truncated |= choice.get("finish_reason") == "length"
                                delta = choice.get("delta") or {}
                                text = delta.get("content")
                                if text:
                                    yield text
                    if truncated:
                        raise IncompleteResponse()
                    break
        finally:
            # Recorded however the stream ends (finished, failed, or closed
            # early by the caller) once the provider has reported usage.
            if usage is not None:
                self._record_usage(usage)
