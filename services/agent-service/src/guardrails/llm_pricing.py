"""Price of language-model usage, from each provider's reported usage.

The rates live in ``config/llm_costs.json`` (``LLM_COSTS_CONFIG`` overrides
the path). Every billed provider call is priced on its own, at the model
that served it, so a turn's cost is the sum of its calls' costs:

- ``input_tokens`` counts every billed input token. The cached subset
  (``cache_read_input_tokens``) and the cache-write subset
  (``cache_creation_input_tokens``) are charged at the input rate times the
  model's cache factors.
- A model entry may carry context ``tiers``: when one call's prompt is
  larger than a tier's ``above_prompt_tokens``, that tier's rates price the
  whole call. The tier is chosen per call, never from a turn's total.
- A model id matches a listed model exactly, or as that model followed by a
  dated or versioned snapshot suffix. Any other id of a listed provider is
  unlisted: it is priced at the highest rate the provider lists, and an
  operator warning names it.
- A provider missing from the cost table is priced at the ``_fallback`` rate
  and an operator warning names it (Bug-1103: spend is never zeroed).

Bug-5755 — the module state (_COST_PER_1K, _FALLBACK_PER_1K, _warned) is
per-process and read-only after load, except _warned, which only de-duplicates
log lines.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional
from uuid import UUID

from shared.llm.adapter import take_billed_calls

logger = logging.getLogger(__name__)

_RATE_KEYS = ("input", "output", "cache_read_factor", "cache_write_factor")

# Used only when the cost file is missing or unreadable. Each rate is the
# highest the shipped cost file lists for that provider (tiers included), so
# without the file no listed model is under-counted.
_DEFAULT_COST_PER_1K: dict[str, dict[str, float]] = {
    "anthropic": {"input": 0.015, "output": 0.075},
    "openai": {"input": 0.03, "output": 0.06},
    # Keys must match the LLMProviderConfig.provider string. Google configs
    # store provider="google" (not "gemini"); deepseek/glm route through the
    # OpenAI-compatible adapter and report their own provider names.
    "gemini": {"input": 0.004, "output": 0.02},
    "google": {"input": 0.004, "output": 0.02},
    "deepseek": {"input": 0.00132, "output": 0.00396},
    "glm": {"input": 0.0006, "output": 0.0022},
}

# Bug-1103 — a provider absent from the cost table is charged this rate, never
# zero, with a durable operator warning. Configurable via the "_fallback" key.
_FALLBACK_PROVIDER_KEY = "_fallback"
_DEFAULT_FALLBACK_PER_1K: dict[str, float] = {"input": 0.005, "output": 0.015}

# Without factors in the cost file, cache reads are charged in full and cache
# writes at the highest common surcharge, so cached input is never
# under-counted.
_DEFAULT_CACHE_READ_FACTOR = 1.0
_DEFAULT_CACHE_WRITE_FACTOR = 1.25

# Prefixes a provider puts in front of the model name: Gemini's "models/",
# and Bedrock's "anthropic." with an optional region ("us.", "global.").
_MODEL_PREFIX = re.compile(r"^(?:models/|(?:[a-z]+\.)?anthropic\.)")
# Snapshot suffixes that name a version of the same model: a date
# ("-20250929", "@20251101", "-2024-08-06"), a numbered release ("-001",
# "-0613"), "-latest", or a Bedrock version ("-v2:0").
_SNAPSHOT_SUFFIX = re.compile(
    r"(?:[-@](?:\d{8}|\d{4}-\d{2}-\d{2}|\d{3,4}|latest)|-v\d+(?::\d+)?)+"
)

_COST_CONFIG_PATH = os.environ.get(
    "LLM_COSTS_CONFIG",
    str(Path(__file__).resolve().parent.parent.parent / "config" / "llm_costs.json"),
)


def _parse_rates(rates: dict, inherited: Optional[dict] = None) -> dict:
    """One cost-file entry as per-1k rates; missing keys come from ``inherited``."""
    base = inherited or {
        "input": 0.0,
        "output": 0.0,
        "cache_read_factor": _DEFAULT_CACHE_READ_FACTOR,
        "cache_write_factor": _DEFAULT_CACHE_WRITE_FACTOR,
    }
    parsed = {
        "input": float(rates.get("input_per_1k", base["input"])),
        "output": float(rates.get("output_per_1k", base["output"])),
        "cache_read_factor": float(rates.get("cache_read_factor", base["cache_read_factor"])),
        "cache_write_factor": float(rates.get("cache_write_factor", base["cache_write_factor"])),
    }
    parsed["tiers"] = sorted(
        (
            {"above_prompt_tokens": int(tier["above_prompt_tokens"]), **_parse_rates(tier, parsed)}
            for tier in rates.get("tiers") or []
        ),
        key=lambda tier: tier["above_prompt_tokens"],
    )
    return parsed


def _highest(entries: Iterable[dict]) -> dict:
    """Rates no lower than any of ``entries`` or their tiers."""
    flat: list[dict] = []
    for entry in entries:
        flat.append(entry)
        flat.extend(entry["tiers"])
    return {**{key: max(e[key] for e in flat) for key in _RATE_KEYS}, "tiers": []}


def _provider_entry(provider: str, rates: dict) -> dict:
    """A provider's listed models, and the rate for any model it does not list.

    The unlisted rate is never below a listed model's: a provider rate set
    lower in the cost file is raised to the priciest listed model, with a
    warning, so an unlisted model is never under-counted.
    """
    own = _parse_rates(rates)
    models = {
        str(name).lower(): _parse_rates(model_rates, own)
        for name, model_rates in (rates.get("models") or {}).items()
    }
    unlisted = _highest([own, *models.values()])
    if unlisted["input"] > own["input"] or unlisted["output"] > own["output"]:
        logger.warning(
            "LLM cost config: provider '%s' rate (input=%s, output=%s per 1k) is "
            "below its priciest listed model; unlisted models are priced at "
            "input=%s, output=%s per 1k",
            provider, own["input"], own["output"], unlisted["input"], unlisted["output"],
        )
    return {"models": models, "unlisted": unlisted}


def _load_cost_table() -> dict[str, dict]:
    """Load the cost file; fall back to the built-in provider rates."""
    try:
        with open(_COST_CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {provider: _provider_entry(provider, rates) for provider, rates in data.items()}
    except FileNotFoundError:
        return _default_cost_table()
    except Exception as exc:
        logger.warning("Failed to load LLM cost config from %s: %s", _COST_CONFIG_PATH, exc)
        return _default_cost_table()


def _default_cost_table() -> dict[str, dict]:
    return {
        provider: _provider_entry(
            provider, {"input_per_1k": rates["input"], "output_per_1k": rates["output"]},
        )
        for provider, rates in _DEFAULT_COST_PER_1K.items()
    }


_COST_PER_1K: dict[str, dict] = _load_cost_table()


def _resolve_fallback_rate() -> dict:
    """The rate applied to providers absent from the cost table (Bug-1103).

    The "_fallback" pseudo-provider is removed from the active rate table so
    it can never be selected by name.
    """
    cfg_fallback = _COST_PER_1K.pop(_FALLBACK_PROVIDER_KEY, None)
    rates = cfg_fallback["unlisted"] if cfg_fallback else None
    if rates and (rates["input"] or rates["output"]):
        return rates
    return _parse_rates({
        "input_per_1k": _DEFAULT_FALLBACK_PER_1K["input"],
        "output_per_1k": _DEFAULT_FALLBACK_PER_1K["output"],
    })


_FALLBACK_PER_1K: dict = _resolve_fallback_rate()

logger.info("LLM cost table loaded with providers: %s", sorted(_COST_PER_1K.keys()))

# Bug-7351 — pre-seed with providers missing from the cost config so the
# startup warning and the runtime warning do not duplicate. Keys are a
# provider, or "provider/model" for an unlisted model.
_warned: set[str] = set()

for _default_provider in _DEFAULT_COST_PER_1K:
    if _default_provider not in _COST_PER_1K:
        logger.warning(
            "Built-in provider '%s' has no entry in cost config — "
            "the unmapped-provider fallback rate will apply",
            _default_provider,
        )
        _warned.add(_default_provider)


def _warn_once(key: str, message: str, *args: object) -> None:
    # Atomic check-and-add: set.add is a single operation.
    prev_len = len(_warned)
    _warned.add(key)
    if len(_warned) > prev_len:
        logger.warning(message, *args)


def _listed_model(models: dict, model: Optional[str]) -> Optional[str]:
    """The listed model ``model`` names exactly or as a snapshot of it."""
    if not isinstance(model, str) or not model.strip():
        return None
    name = _MODEL_PREFIX.sub("", model.strip().lower())
    if name in models:
        return name
    for key in sorted(models, key=len, reverse=True):
        if name.startswith(key) and _SNAPSHOT_SUFFIX.fullmatch(name[len(key):]):
            return key
    return None


def _rates_for(
    provider: str, model: Optional[str], served_model: Optional[str], prompt_tokens: int,
) -> dict:
    entry = _COST_PER_1K.get(provider)
    if not entry:
        _warn_once(
            provider,
            "LLM provider '%s' not in cost table — charging the conservative "
            "fallback rate (input=%s, output=%s per 1k tokens); add it to "
            "config/llm_costs.json for accurate pricing",
            provider, _FALLBACK_PER_1K["input"], _FALLBACK_PER_1K["output"],
        )
        return _FALLBACK_PER_1K
    # The model the provider says served the call prices it; the configured
    # model prices it only when the provider did not name one. A named but
    # unlisted model is never priced as the configured model.
    reported = served_model if isinstance(served_model, str) and served_model.strip() else None
    priced_as = reported or model
    key = _listed_model(entry["models"], priced_as)
    if key is None:
        if priced_as:
            _warn_once(
                f"{provider}/{priced_as}",
                "LLM model '%s' of provider '%s' not in cost table — charging "
                "the provider's highest listed rate (input=%s, output=%s per 1k "
                "tokens); add it to config/llm_costs.json for accurate pricing",
                priced_as, provider,
                entry["unlisted"]["input"], entry["unlisted"]["output"],
            )
        return entry["unlisted"]
    rates = entry["models"][key]
    for tier in rates["tiers"]:
        if prompt_tokens > tier["above_prompt_tokens"]:
            rates = tier
    return rates


def estimate_cost_usd(
    provider: str,
    input_tokens: int,
    output_tokens: int,
    model: Optional[str] = None,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    served_model: Optional[str] = None,
) -> float:
    """USD cost of one call's usage at its provider's and model's price.

    ``input_tokens`` is every input token billed, including the
    ``cache_read_tokens`` and ``cache_write_tokens`` it contains. Without a
    model, the provider's highest listed rate applies.
    """
    rates = _rates_for(provider, model, served_model, input_tokens)
    uncached = max(input_tokens - cache_read_tokens - cache_write_tokens, 0)
    input_cost = rates["input"] * (
        uncached
        + cache_read_tokens * rates["cache_read_factor"]
        + cache_write_tokens * rates["cache_write_factor"]
    )
    return (input_cost + output_tokens * rates["output"]) / 1000.0


@dataclass(frozen=True)
class UsageShare:
    """The part of a usage one provider config incurred, priced at its models."""

    provider: str
    llm_config_id: Optional[UUID]
    input_tokens: int
    output_tokens: int
    cost_usd: float


def merge_shares(*groups: Iterable[UsageShare]) -> tuple[UsageShare, ...]:
    """Shares of the same provider and config added together, first seen first."""
    merged: dict[tuple[str, Optional[UUID]], UsageShare] = {}
    for group in groups:
        for share in group:
            key = (share.provider, share.llm_config_id)
            held = merged.get(key)
            merged[key] = share if held is None else UsageShare(
                share.provider, share.llm_config_id,
                held.input_tokens + share.input_tokens,
                held.output_tokens + share.output_tokens,
                held.cost_usd + share.cost_usd,
            )
    return tuple(merged.values())


@dataclass(frozen=True)
class CallUsage:
    """Tokens and USD cost of the billed calls taken from an adapter, in
    total and per provider config (``shares``) for the cost ledger."""

    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    shares: tuple[UsageShare, ...] = ()


def take_call_usage(adapter: object) -> CallUsage:
    """Take, once, the usage of every billed call ``adapter`` made since the
    last take (retries, failovers and failed calls included), each priced at
    the provider and model that made it and kept under its provider config."""
    config = getattr(adapter, "config", None)
    default_provider = getattr(config, "provider", "")
    default_model = getattr(config, "model_name", None)
    default_config_id = getattr(config, "config_id", None)
    shares: list[UsageShare] = []
    for call in take_billed_calls(adapter):
        call_input = int(call.get("input_tokens") or 0)
        call_output = int(call.get("output_tokens") or 0)
        provider = call.get("provider") or default_provider
        provider = provider if isinstance(provider, str) else ""
        shares.append(UsageShare(
            provider,
            call.get("llm_config_id") if "provider" in call else default_config_id,
            call_input,
            call_output,
            estimate_cost_usd(
                provider,
                call_input,
                call_output,
                model=call.get("model") or default_model,
                cache_read_tokens=int(call.get("cache_read_input_tokens") or 0),
                cache_write_tokens=int(call.get("cache_creation_input_tokens") or 0),
                served_model=call.get("served_model"),
            ),
        ))
    return CallUsage(
        sum(share.input_tokens for share in shares),
        sum(share.output_tokens for share in shares),
        sum(share.cost_usd for share in shares),
        merge_shares(shares),
    )
