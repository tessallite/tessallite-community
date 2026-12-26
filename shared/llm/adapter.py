"""Provider-agnostic LLM client interface and factory.

Shared across all services. Each provider has its own module under
``shared.llm.providers``.
"""
from __future__ import annotations

import asyncio
import errno
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from copy import copy
from dataclasses import dataclass, replace
from typing import AsyncGenerator, Optional
from uuid import UUID

import httpx

from shared.llm.sa_auth import canonical_provider, uses_service_account_auth

ThinkingCallback = Optional[Callable[[str], Awaitable[None]]]

logger = logging.getLogger(__name__)

_RETRY_MAX_ATTEMPTS = 3
_RETRY_BACKOFF_BASE = 1.0  # seconds


def provider_error_detail(response: httpx.Response) -> str:
    """Bound the selected non-streaming error detail, including JSON messages."""
    from shared.config.bootstrap import system_snapshot_get

    try:
        body = response.json()
    except (ValueError, RecursionError):
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    detail = message if isinstance(message, str) and message.strip() else response.text
    return detail[:system_snapshot_get("llm.diagnostic_chars")]


class ProviderHTTPError(RuntimeError):
    """Preserve the provider status independently of diagnostic text."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


class MissingCredentials(ValueError):
    """No credential is available for the provider; an administrator must
    configure one, so retrying cannot help."""


class IncompleteResponse(ValueError):
    def __init__(self):
        super().__init__("Incomplete language model response: output token limit reached. Increase the output limit.")


def classify_provider_error(exc: Exception) -> tuple[str, bool]:
    """Return the public category and whether this failure is transient.

    SDKs may wrap a permanent HTTP failure in a transport exception.
    A numeric provider status always takes precedence over its wrapper.
    """
    if isinstance(exc, IncompleteResponse):
        return "incomplete", False
    if isinstance(exc, MissingCredentials):
        return "authentication", False
    for status in (getattr(exc, "status_code", None), getattr(exc, "code", None),
                   getattr(getattr(exc, "response", None), "status_code", None)):
        if not isinstance(status, int):
            continue
        if status in (401, 403):
            return "authentication", False
        if status == 404:
            return "model_not_found", False
        if status == 429:
            return "rate_limited", True
        if status in (408, 504):
            return "timeout", True
        return "default", status in (502, 503)
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout", True
    if isinstance(exc, (ConnectionError, httpx.NetworkError)):
        return "default", True
    return "default", isinstance(exc, OSError) and exc.errno in (
        errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN, errno.ETIMEDOUT,
    )


@dataclass
class LLMConfig:
    """Resolved LLM configuration ready to build an adapter from."""

    provider: str
    display_name: str
    base_url: Optional[str]
    api_key: Optional[str]
    model_name: str
    max_tokens: Optional[int]  # None: the provider's default
    temperature: float
    timeout_seconds: float
    config: dict = None  # type: ignore[assignment]
    # Id of the LLMProviderConfig row this config was built from, so each
    # billed call's spend is recorded against the config that incurred it.
    config_id: Optional[UUID] = None

    def __post_init__(self):
        self.provider = canonical_provider(self.provider)
        if self.config is None:
            object.__setattr__(self, 'config', {})


class LLMAdapter(ABC):
    """Base class for all LLM provider adapters."""

    supports_thinking: bool = False

    def __init__(self, config: LLMConfig) -> None:
        self.config = config
        # Usage the provider reported for the last call. ``input_tokens`` and
        # ``output_tokens`` count every billed token (cached prompt tokens and
        # thinking tokens included); ``cache_read_input_tokens`` and
        # ``cache_creation_input_tokens``, when present, say how many of the
        # input tokens are billed at the provider's cache rates;
        # ``served_model``, when present, is the model the provider says
        # answered. None until the provider reports usage for the call.
        self.last_usage: Optional[dict] = None
        # Every billed call's usage not yet taken by the accounting owner,
        # each with the provider, configured model and config that made it.
        self._billed_calls: list[dict] = []

    def _begin_call(self) -> None:
        """Forget the previous call's usage when a new call starts, so a call
        that ends before the provider reports usage is never charged with
        another call's."""
        self.last_usage = None

    def _record_usage(self, usage: dict) -> None:
        """Record the usage the provider reported for the current call.

        Called once per call, as soon as the usage is known and before the
        call can still fail (refusal, empty answer, early stream close), so
        a billed call is counted however it ends.
        """
        self.last_usage = usage
        self._billed_calls.append({
            **usage,
            "provider": self.config.provider,
            "model": self.config.model_name,
            "llm_config_id": getattr(self.config, "config_id", None),
        })

    def take_billed_calls(self) -> list[dict]:
        """Hand over, once, the usage of every billed call since the last take."""
        calls, self._billed_calls = self._billed_calls, []
        return calls

    @abstractmethod
    async def complete(
        self,
        system: str,
        user: str,
        on_thinking: ThinkingCallback = None,
        response_json: bool = False,
        cache_system_prefix: bool = False,
    ) -> str:
        """Send a completion request and return the raw text response.

        If ``on_thinking`` is provided and the provider supports extended
        thinking, thinking tokens are passed to the callback as they are
        received; only the answer text is returned.

        R5 (F6) — when ``response_json`` is True the adapter requests the
        provider's native JSON-output mode where supported (OpenAI-family
        ``response_format: json_object``, Gemini ``response_mime_type:
        application/json``), guaranteeing the response is valid JSON and
        eliminating the dominant parse-failure class (markdown fences /
        prose-wrapped output). Providers that genuinely lack a plain
        JSON-object mode (Anthropic) ignore the flag and rely on the
        JSON-in-text parser as the documented fallback — never a silent
        downgrade to a broken request. Defaults False so narration, judge,
        correction, and test calls are unchanged.

        R1 (F1) — when ``cache_system_prefix`` is True the adapter marks the
        ``system`` string as a cacheable prefix where the provider supports
        native prompt caching (Anthropic ``cache_control: ephemeral`` on the
        system block). This is a MARKER only: the rendered system text is
        byte-identical with or without the flag, so it can never change what
        the model reads — it only lets the provider serve a repeated stable
        prefix from cache. Providers without native caching ignore the flag
        (explicit no-op — implicit prefix caching or none). Defaults False so
        every existing caller is unchanged.
        """
        ...

    @abstractmethod
    async def stream_complete(
        self,
        system: str,
        user: str,
        on_thinking: ThinkingCallback = None,
        response_json: bool = False,
        cache_system_prefix: bool = False,
    ) -> AsyncGenerator[str, None]:
        """Stream answer tokens. Yields text deltas as they arrive.
        Thinking tokens (if any) are routed to ``on_thinking`` instead.
        Must record the reported usage (``_record_usage``) when the stream
        ends, also when it fails or the caller stops reading early.

        See ``complete`` for ``response_json`` (R5/F6) and
        ``cache_system_prefix`` (R1/F1) semantics."""
        ...

    async def test(self) -> dict:
        """Send a minimal ping prompt and return latency/success info."""
        from shared.config.bootstrap import system_snapshot_get

        start = time.monotonic()
        try:
            # One cancellation deadline covers provider I/O and retry backoff.
            window = float(system_snapshot_get("control.llm_config_timeout"))
            async with asyncio.timeout(window) as deadline:
                await RetryingAdapter(self).complete(
                    system="You are a test assistant.",
                    user="Reply with exactly: OK",
                    deadline=deadline.when(),
                )
            elapsed = int((time.monotonic() - start) * 1000)
            return {"ok": True, "latency_ms": elapsed, "error": None}
        except IncompleteResponse as exc:
            error = str(exc)
        except (TimeoutError, httpx.TimeoutException):
            error = "Provider test timed out. Check the provider and timeout settings."
        except Exception as exc:
            if getattr(exc, "status_code", None) in (401, 403) or getattr(exc, "code", None) in (401, 403):
                error = "Provider rejected access. Check credentials and model permissions."
            elif classify_provider_error(exc)[1]:
                error = "Provider test exhausted retries. Check provider availability and rate limits."
            else:
                error = "Provider test failed. Check credentials and model settings."
        return {"ok": False, "latency_ms": None, "error": error}


def _default_stream_idle_timeout() -> float:
    """Resolve the configured idle timeout; tolerate a missing settings
    module (tests that construct adapters without the platform config)."""
    try:
        from shared.config.settings import get_settings

        return float(get_settings().LLM_STREAM_IDLE_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001 — never block an adapter on config
        return 30.0


async def _with_idle_timeout(
    stream: AsyncGenerator[str, None],
    idle_timeout: float,
    *,
    label: str = "",
) -> AsyncGenerator[str, None]:
    """Bug-10076 — re-yield ``stream`` but fail when the provider is silent
    for longer than ``idle_timeout`` seconds between two tokens (or before
    the first one).

    The provider adapters bound only the HTTP connection, so a stream that
    opened and then produced nothing hung the turn indefinitely while the
    SSE heartbeats kept the client waiting. A ``TimeoutError`` is raised so
    the retry gate treats it exactly like a network timeout: retried before
    the first token, surfaced (never silently continued) afterwards.
    """
    iterator = stream.__aiter__()
    try:
        while True:
            try:
                token = await asyncio.wait_for(
                    iterator.__anext__(), timeout=idle_timeout
                )
            except StopAsyncIteration:
                return
            except asyncio.TimeoutError as exc:
                raise TimeoutError(
                    f"LLM stream {label} produced no token for "
                    f"{idle_timeout:g}s"
                ) from exc
            yield token
    finally:
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:  # noqa: BLE001 — cleanup must not mask the cause
                pass


def take_billed_calls(adapter: object) -> list[dict]:
    """The usage of every billed call ``adapter`` made since the last take.

    An adapter without a call ledger (a test double or other duck-typed
    adapter) reports only its last call, through ``last_usage``.
    """
    take = getattr(type(adapter), "take_billed_calls", None)
    if take is not None:
        return take(adapter)
    usage = getattr(adapter, "last_usage", None)
    return [dict(usage)] if isinstance(usage, dict) and usage else []


def same_credentials(primary: LLMConfig, other: LLMConfig) -> bool:
    """Failover can change models, never payer or destination."""
    if primary.provider != other.provider or primary.base_url != other.base_url:
        return False
    if uses_service_account_auth(primary.provider, primary.config):
        return uses_service_account_auth(other.provider, other.config) and all(
            primary.config.get(k) == other.config.get(k) for k in ("google_project", "google_location")
        )
    if uses_service_account_auth(other.provider, other.config):
        return False
    if primary.config.get("use_operator") is True:
        return other.config.get("use_operator") is True and not other.api_key
    return bool(primary.api_key) and primary.api_key == other.api_key and not other.config.get("use_operator")


class RetryingAdapter:
    """Wraps a primary LLMAdapter with retry + optional provider failover.

    When ``fallback_configs`` is provided, the wrapper tries each fallback
    provider in order if the primary exhausts all retry attempts.

    Scope constraint: failover only applies at the start of a new call.
    It does NOT attempt to resume a partially-streamed response from a
    different provider.
    """

    def __init__(
        self,
        primary: LLMAdapter,
        fallback_configs: list[LLMConfig] | None = None,
        stream_idle_timeout: float | None = None,
    ) -> None:
        self._primary = primary
        self.admit_retry: Callable[[list[dict]], None] | None = None
        self._fallback_configs = fallback_configs or []
        # Bug-10076 — longest silence tolerated between streamed tokens.
        self._stream_idle_timeout = (
            stream_idle_timeout
            if stream_idle_timeout is not None
            else _default_stream_idle_timeout()
        )
        # Expose the primary adapter's attributes for usage tracking
        self.last_usage = primary.last_usage
        self.config = primary.config
        # Usage of every billed attempt (retries and failovers included),
        # each priced at the provider and model that served it.
        self._billed_calls: list[dict] = []

    def _collect_billed_calls(self, adapter: LLMAdapter) -> None:
        self._billed_calls.extend(take_billed_calls(adapter))

    def take_billed_calls(self) -> list[dict]:
        """Hand over, once, the usage of every billed attempt since the last take."""
        calls, self._billed_calls = self._billed_calls, []
        return calls

    @property
    def supports_thinking(self) -> bool:
        return self._primary.supports_thinking

    def _build_fallback_adapters(self) -> list[LLMAdapter]:
        adapters: list[LLMAdapter] = []
        for cfg in self._fallback_configs:
            if not same_credentials(self.config, cfg):
                continue
            try:
                adapters.append(build_adapter(cfg))
            except Exception as exc:
                logger.warning(
                    "Cannot build fallback adapter for %s/%s: %s",
                    cfg.provider, cfg.display_name, exc,
                )
        return adapters

    async def complete(
        self,
        system: str,
        user: str,
        on_thinking: ThinkingCallback = None,
        response_json: bool = False,
        cache_system_prefix: bool = False,
        *,
        deadline: float | None = None,
    ) -> str:
        """Complete with retry on primary, then failover to fallbacks.

        Bug-7587 -- suppress thinking callback on retry/failover so
        previously-delivered thinking tokens are not duplicated in the
        persisted thought_summary or streamed SSE events.  Uses a tracking
        wrapper (matching stream_complete) that only sets the flag when a
        thinking token is actually delivered, so retries after a pre-token
        failure preserve thinking on the successful attempt.
        """
        adapters = [self._primary] + self._build_fallback_adapters()
        last_error: Exception | None = None
        thinking_emitted = False

        for idx, adapter in enumerate(adapters):
            for attempt in range(1, _RETRY_MAX_ATTEMPTS + 1):
                if (idx or attempt > 1) and self.admit_retry is not None:
                    self.admit_retry(self._billed_calls)
                # Bug-7587 -- suppress thinking on retry/failover after
                # thinking has already been delivered.
                effective_thinking: ThinkingCallback = (
                    None if thinking_emitted else on_thinking
                )

                async def _tracking_complete_thinking(token: str) -> None:
                    nonlocal thinking_emitted
                    thinking_emitted = True
                    if effective_thinking is not None:
                        await effective_thinking(token)

                wrapped: ThinkingCallback = (
                    _tracking_complete_thinking if on_thinking is not None else None
                )
                # A synchronous SDK may continue in a worker after cancellation.
                # Limit its own request too, without mutating a reusable provider.
                if deadline is not None:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        raise TimeoutError
                    adapter = copy(adapter)
                    adapter.config = replace(
                        adapter.config, timeout_seconds=min(adapter.config.timeout_seconds, remaining),
                    )
                    adapter._billed_calls = []
                try:
                    result = await adapter.complete(
                        system, user, on_thinking=wrapped,
                        response_json=response_json,
                        cache_system_prefix=cache_system_prefix,
                    )
                    if idx > 0:
                        logger.info(
                            "LLM failover succeeded: primary=%s failed, "
                            "fallback=%s/%s",
                            self._primary.config.provider,
                            adapter.config.provider,
                            adapter.config.display_name,
                        )
                    return result
                except Exception as exc:
                    last_error = exc
                    if isinstance(exc, IncompleteResponse):
                        raise
                    if not classify_provider_error(exc)[1]:
                        break  # non-retryable -- skip to next adapter
                    if attempt < _RETRY_MAX_ATTEMPTS:
                        wait = _RETRY_BACKOFF_BASE * (2 ** (attempt - 1))
                        logger.debug(
                            "LLM call %s/%s attempt %d failed (%s), "
                            "retrying in %.1fs",
                            adapter.config.provider,
                            adapter.config.display_name,
                            attempt,
                            type(exc).__name__,
                            wait,
                        )
                        await asyncio.sleep(wait)
                finally:
                    # A failed attempt the provider billed is still spend.
                    self.last_usage = adapter.last_usage
                    self._collect_billed_calls(adapter)

            logger.warning(
                "LLM adapter %s/%s exhausted retries: %s",
                adapter.config.provider,
                adapter.config.display_name,
                last_error,
            )

        raise last_error or RuntimeError("All LLM adapters failed")

    async def stream_complete(
        self,
        system: str,
        user: str,
        on_thinking: ThinkingCallback = None,
        response_json: bool = False,
        cache_system_prefix: bool = False,
    ) -> AsyncGenerator[str, None]:
        """Stream with retry on primary only before any user-visible token.

        Bug-7587 -- thinking-token callbacks are user-visible output: once
        emitted they cannot be retracted.  On retry we suppress the callback
        so previously-delivered thinking tokens are not duplicated.  If
        thinking was emitted before a failure we also treat it as "emitted"
        for the retry-gate, preventing a retry that would duplicate the
        thinking prefix.
        """
        last_error: Exception | None = None
        thinking_emitted = False

        for attempt in range(1, _RETRY_MAX_ATTEMPTS + 1):
            emitted = False

            # Bug-7587 -- after a failed attempt that already delivered
            # thinking tokens, suppress the callback on retry so the same
            # thinking content is not sent twice.
            effective_thinking: ThinkingCallback = (
                None if thinking_emitted else on_thinking
            )

            # Track whether this attempt emits thinking tokens.
            thinking_emitted_this_attempt = False

            async def _tracking_thinking(token: str) -> None:
                nonlocal thinking_emitted, thinking_emitted_this_attempt
                thinking_emitted = True
                thinking_emitted_this_attempt = True
                if effective_thinking is not None:
                    await effective_thinking(token)

            wrapped_thinking: ThinkingCallback = (
                _tracking_thinking if on_thinking is not None else None
            )

            guarded: AsyncGenerator[str, None] | None = None
            try:
                stream = self._primary.stream_complete(
                    system, user, on_thinking=wrapped_thinking,
                    response_json=response_json,
                    cache_system_prefix=cache_system_prefix,
                )
                guarded = _with_idle_timeout(
                    stream, self._stream_idle_timeout,
                    label=f"{self._primary.config.provider}/{self._primary.config.model_name}",
                )
                async for token in guarded:
                    emitted = True
                    yield token
                self.last_usage = self._primary.last_usage
                return
            except Exception as exc:
                last_error = exc
                if self._primary.last_usage is not None:
                    self.last_usage = self._primary.last_usage
                # Bug-7587 -- thinking tokens are user-visible; treat them
                # the same as emitted answer tokens for the retry gate.
                if emitted or thinking_emitted_this_attempt:
                    logger.warning(
                        "LLM stream %s failed after emitting output "
                        "(answer=%s, thinking=%s); not retrying "
                        "to avoid duplicate streamed text",
                        self._primary.config.provider,
                        emitted,
                        thinking_emitted_this_attempt,
                    )
                    break
                if not classify_provider_error(exc)[1]:
                    break
                if attempt < _RETRY_MAX_ATTEMPTS:
                    wait = _RETRY_BACKOFF_BASE * (2 ** (attempt - 1))
                    logger.debug(
                        "LLM stream %s attempt %d failed (%s), retrying in %.1fs",
                        self._primary.config.provider,
                        attempt,
                        type(exc).__name__,
                        wait,
                    )
                    await asyncio.sleep(wait)
            finally:
                # Collected however the attempt ends: answered, failed, or
                # closed early by the caller. Closing the provider stream
                # first lets it record the usage it has received.
                if guarded is not None:
                    await guarded.aclose()
                self._collect_billed_calls(self._primary)
        raise last_error or RuntimeError("Primary LLM adapter streaming failed")

    async def test(self) -> dict:
        return await self._primary.test()


_ENV_API_KEY_VARS = {
    "google": "GOOGLE_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "glm": "GLM_API_KEY",
}


def _env_api_key(provider: str) -> Optional[str]:
    """Operator-configured bring-your-own API key for ``provider`` from the
    process environment.

    Only for configurations explicitly selecting the shared provider budget.
    """
    import os

    var = _ENV_API_KEY_VARS.get(provider)
    value = os.environ.get(var) if var else None
    return value or None


def validate_provider_options(
    provider: str, base_url: str | None, options: dict, *, has_key: bool = False,
) -> None:
    provider = canonical_provider(provider)
    if provider == "google" and base_url:
        raise ValueError("Google configurations do not support a custom base URL.")
    if provider == "google" and options.get("google_mode", "api_key") not in ("api_key", "", "vertex_ai"):
        raise ValueError("Choose API key or Vertex AI for Google.")
    if not isinstance(options.get("use_operator", False), bool):
        raise ValueError("use_operator must be a boolean.")
    if options.get("use_operator"):
        if provider not in _ENV_API_KEY_VARS or uses_service_account_auth(provider, options):
            raise ValueError("This provider mode does not support an operator key.")
        if base_url:
            raise ValueError("Operator keys require the default provider endpoint.")
        if has_key:
            raise ValueError("Clear the project key before selecting the operator key.")


def build_adapter(config: LLMConfig) -> LLMAdapter:
    """Factory: build the right adapter based on provider name.

    Bug-7108 — defensively validates ``config.base_url`` against the
    shared SSRF allowlist before constructing the adapter.  This is the
    last-resort enforcement point; API-layer validators should reject
    earlier where possible.
    """
    from shared.llm.base_url_validator import validate_llm_base_url

    validate_llm_base_url(config.base_url)

    validate_provider_options(config.provider, config.base_url, config.config, has_key=bool(config.api_key))
    if config.config.get("use_operator") is True:
        config = replace(config, api_key=_env_api_key(config.provider))
        if not (config.api_key or "").strip():
            raise MissingCredentials(
                "No API key configured for the selected operator key. "
                "Ask the operator to configure it or select a project key in Project Settings."
            )
    if not (config.api_key or "").strip() and not uses_service_account_auth(config.provider, config.config):
        raise MissingCredentials(
            f"No API key configured for provider '{config.provider}'. "
            "Set a project key or explicitly select an available operator key in Project Settings."
        )
    if config.provider in ("openai", "deepseek", "glm", "ollama"):
        from shared.llm.providers.openai_compat import OpenAICompatibleAdapter

        return OpenAICompatibleAdapter(config)
    if config.provider == "google":
        from shared.llm.providers.google import GoogleAdapter

        return GoogleAdapter(config)
    if config.provider == "anthropic":
        from shared.llm.providers.anthropic import AnthropicAdapter

        return AnthropicAdapter(config)
    raise ValueError(f"Unknown LLM provider: {config.provider}")


def build_retrying_adapter(config: LLMConfig) -> RetryingAdapter:
    return RetryingAdapter(build_adapter(config))


def decrypt_api_key(encrypted: Optional[bytes]) -> Optional[str]:
    """Decrypt a Fernet-encrypted API key."""
    if encrypted is None:
        return None
    from cryptography.fernet import InvalidToken

    try:
        from shared.security.credential_crypto import decrypt_str
        return decrypt_str(encrypted)
    except (InvalidToken, UnicodeDecodeError) as exc:
        raise ValueError("Cannot read the saved LLM API key. Re-enter it in Project Settings.") from exc


def to_llm_config(record) -> LLMConfig:
    """Convert an ``LLMProviderConfig`` ORM record to an ``LLMConfig``."""
    return LLMConfig(
        provider=record.provider,
        display_name=record.display_name,
        base_url=record.base_url,
        api_key=decrypt_api_key(record.encrypted_api_key),
        model_name=record.model_name,
        max_tokens=record.max_tokens,
        temperature=record.temperature,
        timeout_seconds=record.timeout_seconds,
        config=getattr(record, 'config', None) or {},
        config_id=getattr(record, 'id', None),
    )
