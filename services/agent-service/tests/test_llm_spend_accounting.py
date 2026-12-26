"""LLM spend is priced per billed call from the provider's reported usage, at
the serving model's price, cache rates and context tier, and reaches the
budget ledger however the call ends (Bug-13565, Bug-17434, Bug-17435,
Bug-17436, Bug-17437)."""
from __future__ import annotations

import json
import logging
import types
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from shared.db.models import AgentConversation
from shared.llm.adapter import LLMConfig, RetryingAdapter
from shared.llm.providers.anthropic import AnthropicAdapter
from shared.llm.providers.openai_compat import OpenAICompatibleAdapter
from src.guardrails import budget, llm_pricing

# Captured before any test patches httpx, so a test that serves more than one
# response builds each fake client on the real one, never on an earlier fake.
_REAL_ASYNC_CLIENT = httpx.AsyncClient
_SHIPPED_COSTS = Path(llm_pricing.__file__).resolve().parents[2] / "config" / "llm_costs.json"


def _use_cost_file(monkeypatch, path) -> None:
    monkeypatch.setattr(llm_pricing, "_COST_CONFIG_PATH", str(path))
    monkeypatch.setattr(llm_pricing, "_COST_PER_1K", llm_pricing._load_cost_table())


@pytest.fixture
def shipped_prices(monkeypatch):
    _use_cost_file(monkeypatch, _SHIPPED_COSTS)


@pytest.fixture
def acme_prices(tmp_path, monkeypatch):
    cfg = {"acme": {
        "input_per_1k": 0.02, "output_per_1k": 0.1,
        "cache_read_factor": 0.1, "cache_write_factor": 1.25,
        "models": {
            "acme-big": {"input_per_1k": 0.01, "output_per_1k": 0.05},
            "acme-big-2": {"input_per_1k": 0.004, "output_per_1k": 0.02,
                           "cache_read_factor": 0.05},
        },
    }}
    path = tmp_path / "costs.json"
    path.write_text(json.dumps(cfg))
    _use_cost_file(monkeypatch, path)


def _llm_config(provider: str, model: str) -> LLMConfig:
    return LLMConfig(
        provider=provider, display_name=provider, base_url=f"https://api.{provider}.test",
        api_key="key", model_name=model, max_tokens=64, temperature=0.0,
        timeout_seconds=60, config={}, config_id=uuid.uuid4(),
    )


def _serve(monkeypatch, body: dict) -> None:
    def _factory(*_args, **kwargs):
        kwargs.pop("timeout", None)
        transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=body))
        return _REAL_ASYNC_CLIENT(transport=transport, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _factory)


def _anthropic_refusal(monkeypatch, reason="refusal") -> AnthropicAdapter:
    monkeypatch.setattr(
        "shared.llm.providers.anthropic.system_snapshot_get",
        lambda key: {"anthropic": "https://api.anthropic.test"} if "endpoints" in key
        else ("2023-06-01" if key == "llm.anthropic_api_version" else None),
    )
    _serve(monkeypatch, {
        "content": [], "stop_reason": reason,
        "usage": {"input_tokens": 1_000, "cache_read_input_tokens": 6_000,
                  "cache_creation_input_tokens": 0, "output_tokens": 100},
    })
    return AnthropicAdapter(_llm_config("anthropic", "claude-sonnet-4-5"))


_GOOGLE_CONFIG_ID = uuid.uuid4()
_OPENAI_CONFIG_ID = uuid.uuid4()


class _Billed:
    """An adapter whose billed calls are already recorded."""

    def __init__(self, calls: list[dict]) -> None:
        self.config = types.SimpleNamespace(
            provider="google", model_name="gemini-2.5-pro", config_id=_GOOGLE_CONFIG_ID,
        )
        self._calls = calls

    def take_billed_calls(self) -> list[dict]:
        calls, self._calls = self._calls, []
        return calls


def _cost_cfg(daily_cost_budget_usd: float) -> MagicMock:
    cfg = MagicMock()
    cfg.project_id = "p"
    cfg.daily_token_budget = 0
    cfg.daily_cost_budget_usd = daily_cost_budget_usd
    return cfg


async def _persisted_ledger(outcome, cfg, llm_provider: str) -> list:
    """The cost ledger rows ``persist_turn`` writes for ``outcome``, called
    as the message endpoints call it."""
    from shared.db.models import AgentCostEntry
    from src.pipeline import persist_turn

    db = AsyncMock()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None)))
    added = []
    db.add = added.append
    await persist_turn(
        db, types.SimpleNamespace(id=uuid.uuid4()), 0, "question", outcome, 0.0,
        cfg=cfg, llm_provider=llm_provider,
    )
    return [row for row in added if isinstance(row, AgentCostEntry)]


class TestModelResolution:
    def test_listed_model_and_its_snapshots_get_its_rate(self, acme_prices):
        for model in (
            "acme-big-2", "ACME-BIG-2", "acme-big-2-20260101", "acme-big-2@20260101",
            "acme-big-2-2026-01-01", "acme-big-2-001", "acme-big-2-latest",
            "models/acme-big-2", "global.anthropic.acme-big-2-v1:0",
        ):
            cost = budget.estimate_cost_usd("acme", 1000, 1000, model=model)
            assert cost == pytest.approx(0.004 + 0.02), model

    def test_unrecognised_suffix_or_unknown_model_gets_the_highest_listed_rate(
        self, acme_prices, caplog,
    ):
        caplog.set_level(logging.WARNING, logger=llm_pricing.__name__)
        for model in ("acme-big-2-turbo", "acme-big-ultra", "zeta-1", None):
            cost = budget.estimate_cost_usd("acme", 1000, 1000, model=model)
            assert cost == pytest.approx(0.02 + 0.1), model
        assert "acme-big-2-turbo" in caplog.text and "zeta-1" in caplog.text

    def test_provider_rate_below_a_listed_model_never_prices_unlisted_models_lower(
        self, tmp_path, monkeypatch,
    ):
        path = tmp_path / "costs.json"
        path.write_text(json.dumps({"acme": {
            "input_per_1k": 0.001, "output_per_1k": 0.002,
            "models": {"acme-big": {
                "input_per_1k": 0.01, "output_per_1k": 0.05,
                "tiers": [{"above_prompt_tokens": 100, "input_per_1k": 0.03,
                           "output_per_1k": 0.06}],
            }},
        }}))
        _use_cost_file(monkeypatch, path)
        assert budget.estimate_cost_usd("acme", 1000, 1000, model="acme-new") == (
            pytest.approx(0.03 + 0.06)
        )

    def test_served_model_prices_the_call_and_the_configured_model_only_without_one(
        self, acme_prices, caplog,
    ):
        caplog.set_level(logging.WARNING, logger=llm_pricing.__name__)
        assert budget.estimate_cost_usd(
            "acme", 1000, 1000, model="acme-big", served_model="acme-big-2-20260101",
        ) == pytest.approx(0.004 + 0.02)
        for absent in (None, "", "  "):
            assert budget.estimate_cost_usd(
                "acme", 1000, 1000, model="acme-big", served_model=absent,
            ) == pytest.approx(0.01 + 0.05)
        # A served model the cost table does not list is never priced as the
        # cheaper configured model.
        assert budget.estimate_cost_usd(
            "acme", 1000, 1000, model="acme-big", served_model="acme-internal-7",
        ) == pytest.approx(0.02 + 0.1)
        assert "acme-internal-7" in caplog.text

    @pytest.mark.asyncio
    async def test_unlisted_served_model_crosses_a_cost_budget(self, shipped_prices):
        usage = llm_pricing.take_call_usage(_Billed([
            {"input_tokens": 1_000, "output_tokens": 1_000, "provider": "openai",
             "model": "gpt-4o-mini", "served_model": "unlisted-model"},
        ]))
        assert usage.cost_usd == pytest.approx(0.03 + 0.06)
        with patch.object(budget, "_today_usage", return_value=(0, 0.0)):
            breach = await budget.check_budget_post_turn(
                AsyncMock(), _cost_cfg(0.05), turn_input_tokens=usage.input_tokens,
                turn_output_tokens=usage.output_tokens, provider="openai",
                turn_cost_usd=usage.cost_usd,
            )
        assert breach == "daily_cost_budget_exceeded"

    def test_cache_tokens_are_priced_at_the_model_factors(self, acme_prices):
        cost = budget.estimate_cost_usd(
            "acme", 10_000, 0, model="acme-big",
            cache_read_tokens=6_000, cache_write_tokens=2_000,
        )
        assert cost == pytest.approx(0.01 * (2 + 6 * 0.1 + 2 * 1.25))

    def test_built_in_rates_never_under_price_a_shipped_model(self, monkeypatch):
        _use_cost_file(monkeypatch, _SHIPPED_COSTS)
        shipped = llm_pricing._COST_PER_1K
        built_in = llm_pricing._default_cost_table()
        for provider, entry in built_in.items():
            assert entry["unlisted"]["input"] >= shipped[provider]["unlisted"]["input"], provider
            assert entry["unlisted"]["output"] >= shipped[provider]["unlisted"]["output"], provider


class TestShippedPrices:
    def test_deepseek_v4_pro_is_priced_at_its_peak_rate(self, shipped_prices):
        assert budget.estimate_cost_usd(
            "deepseek", 10_000, 1_000, model="deepseek-v4-pro",
        ) == pytest.approx(0.01716)

    @pytest.mark.parametrize("prompt_tokens, input_rate", [
        (199_999, 0.00125), (200_000, 0.00125), (200_001, 0.0025),
    ])
    def test_gemini_pro_context_tier_follows_the_call_prompt_size(
        self, shipped_prices, prompt_tokens, input_rate,
    ):
        cost = budget.estimate_cost_usd("google", prompt_tokens, 0, model="gemini-2.5-pro")
        assert cost == pytest.approx(prompt_tokens * input_rate / 1000)

    def test_gemini_pro_long_prompt_is_priced_at_the_upper_tier(self, shipped_prices):
        assert budget.estimate_cost_usd(
            "google", 210_000, 1_000, model="gemini-2.5-pro",
        ) == pytest.approx(0.540)
        assert budget.estimate_cost_usd(
            "google", 210_000, 1_000, model="gemini-2.5-pro", cache_read_tokens=100_000,
        ) == pytest.approx(0.315)

    @pytest.mark.asyncio
    async def test_each_call_keeps_its_own_tier_model_and_provider(self, shipped_prices):
        from src.pipeline import TurnOutcome, _accumulate_usage

        totals = {"input": 0, "output": 0, "cost": 0.0}
        _accumulate_usage(_Billed([
            {"input_tokens": 150_000, "output_tokens": 0},
            {"input_tokens": 150_000, "output_tokens": 0},
        ]), totals)
        # A later call made by another provider config and model.
        _accumulate_usage(_Billed([
            {"input_tokens": 1_000, "output_tokens": 1_000, "provider": "openai",
             "model": "gpt-4o", "llm_config_id": _OPENAI_CONFIG_ID},
        ]), totals)
        assert (totals["input"], totals["output"]) == (301_000, 1_000)
        assert totals["cost"] == pytest.approx(0.3875)

        outcome = TurnOutcome(
            answer_text="a", status="ok", plan=None, semantic_query=None,
            routed_sql=None, route=None, rows_returned=0, guardrail_actions=[],
            usage_input_tokens=totals["input"], usage_output_tokens=totals["output"],
            usage_cost_usd=totals["cost"], usage_shares=totals["shares"], provider="openai",
        )
        cfg = types.SimpleNamespace(
            project_id=uuid.uuid4(), answer_llm_config_id=_OPENAI_CONFIG_ID,
            daily_token_budget=0, daily_cost_budget_usd=0, judge_mode="async",
        )
        rows = await _persisted_ledger(outcome, cfg, "openai")
        assert sorted(
            (r.provider, r.llm_config_id, r.input_tokens, r.output_tokens) for r in rows
        ) == sorted([
            ("google", _GOOGLE_CONFIG_ID, 300_000, 0),
            ("openai", _OPENAI_CONFIG_ID, 1_000, 1_000),
        ])
        cost = {r.provider: r.estimated_cost_usd for r in rows}
        assert cost["google"] == pytest.approx(0.375)
        assert cost["openai"] == pytest.approx(0.0125)

    @pytest.mark.asyncio
    async def test_long_gemini_call_crosses_a_cost_budget(self, shipped_prices):
        usage = llm_pricing.take_call_usage(
            _Billed([{"input_tokens": 210_000, "output_tokens": 1_000}])
        )
        with patch.object(budget, "_today_usage", return_value=(0, 0.0)):
            breach = await budget.check_budget_post_turn(
                AsyncMock(), _cost_cfg(0.40), turn_input_tokens=usage.input_tokens,
                turn_output_tokens=usage.output_tokens, provider="google",
                turn_cost_usd=usage.cost_usd,
            )
        assert breach == "daily_cost_budget_exceeded"

    @pytest.mark.asyncio
    async def test_openai_cached_input_is_priced_from_the_adapter_usage(
        self, shipped_prices, monkeypatch,
    ):
        _serve(monkeypatch, {
            "model": "gpt-4o-2024-08-06",
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 10_000, "completion_tokens": 1_000,
                      "prompt_tokens_details": {"cached_tokens": 8_000}},
        })
        adapter = RetryingAdapter(OpenAICompatibleAdapter(_llm_config("openai", "gpt-4o")))
        await adapter.complete("s", "u")

        usage = llm_pricing.take_call_usage(adapter)
        assert usage.cost_usd == pytest.approx(0.025)

        db = AsyncMock()
        added = []
        db.add = added.append
        await budget.record_turn_cost(
            db=db, project_id=uuid.uuid4(), turn_id=None, llm_config_id=None,
            provider="openai", input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens, cost_usd=usage.cost_usd,
        )
        assert added[0].estimated_cost_usd == pytest.approx(0.025)
        with patch.object(budget, "_today_usage", return_value=(0, 0.0)):
            assert await budget.check_budget_post_turn(
                db, _cost_cfg(0.030), turn_input_tokens=usage.input_tokens,
                turn_output_tokens=usage.output_tokens, provider="openai",
                turn_cost_usd=usage.cost_usd,
            ) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["refusal", "max_tokens"])
async def test_refused_planner_call_is_charged_to_the_turn(shipped_prices, monkeypatch, reason):
    """A provider refusal stays a refusal, and the call it billed reaches the
    turn's usage and the ledger."""
    from src.pipeline import run_turn

    claude = _anthropic_refusal(monkeypatch, reason)
    bundle = types.SimpleNamespace(
        system="system", user="user", narration_system="narration",
        allow_list_model_ids=[uuid.uuid4()], model_profiles=[], persona_scopes=None,
        prior_questions=[], previous_plan=None,
    )
    cfg = types.SimpleNamespace(
        project_id=uuid.uuid4(), judge_mode="async", safety_policy="",
        max_query_complexity=0, chart_type_selector="none", agent_output_format="plain",
    )
    conversation = types.SimpleNamespace(id=uuid.uuid4(), persona_id=None, pinned_model_id=None)

    with patch("src.pipeline.assemble_prompt", AsyncMock(return_value=bundle)), \
         patch("src.pipeline.resolve_agent_llm_failover_configs",
               AsyncMock(return_value=[claude.config])), \
         patch("src.pipeline.build_adapter", return_value=claude), \
         patch("src.pipeline.check_budget", AsyncMock(return_value=None)):
        outcome = await run_turn(
            db=AsyncMock(), cfg=cfg, conversation=conversation,
            user_message="question", jwt_token="token",
        )

    assert outcome.status == "error"
    assert outcome.answer_text and "declined" not in outcome.answer_text
    if reason == "max_tokens":
        assert "incomplete" in outcome.answer_text
    assert (outcome.usage_input_tokens, outcome.usage_output_tokens) == (7_000, 100)
    assert outcome.usage_cost_usd == pytest.approx(0.003 + 0.0018 + 0.0015)

    # The refused turn names no answering provider; the message endpoints
    # pass ``outcome.provider or ""``. The spend still lands on Anthropic.
    cfg.answer_llm_config_id = claude.config.config_id
    cfg.daily_token_budget = 0
    cfg.daily_cost_budget_usd = 0
    [row] = await _persisted_ledger(outcome, cfg, outcome.provider or "")
    assert (row.provider, row.llm_config_id) == ("anthropic", claude.config.config_id)
    assert (row.input_tokens, row.output_tokens) == (7_000, 100)
    assert row.estimated_cost_usd == pytest.approx(0.0063)


@pytest.mark.asyncio
async def test_failed_judge_and_correction_calls_carry_their_billed_usage(
    shipped_prices, monkeypatch,
):
    from src.judge.judge import run_judge
    from src.pipeline import _attempt_tool_call_correction

    claude = _anthropic_refusal(monkeypatch)
    with patch("src.judge.judge.resolve_agent_llm_config", AsyncMock(return_value=claude.config)), \
         patch("src.judge.judge.build_adapter", return_value=claude):
        judged = await run_judge(
            db=AsyncMock(), cfg=types.SimpleNamespace(project_id=uuid.uuid4(), judge_rubric_id=None),
            system_prompt="## TASK\nTest", user_message="q", plan=None,
            answer_text="a", sample_rows=[],
        )
    assert judged.verdict == "unknown"
    assert (judged.usage_input_tokens, judged.usage_output_tokens) == (7_000, 100)
    assert judged.usage_cost_usd == pytest.approx(0.0063)

    db = AsyncMock()
    db.execute = AsyncMock(return_value=MagicMock(
        scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[]))),
    ))
    totals = {"input": 0, "output": 0, "cost": 0.0}
    corrected = await _attempt_tool_call_correction(
        RetryingAdapter(claude), "bad", "parse error",
        db, AgentConversation(id=uuid.uuid4()), totals,
    )
    assert corrected is None
    assert (totals["input"], totals["output"]) == (7_000, 100)
    assert totals["cost"] == pytest.approx(0.0063)
