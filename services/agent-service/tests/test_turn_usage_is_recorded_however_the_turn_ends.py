"""What a turn spent on model calls is recorded however the turn ends.

A clarification, a refusal or an error outcome after a paid planner call
carries the usage of that call, so the cost ledger and the budgets count it.
A turn that ends before any model call has no usage.
"""
from __future__ import annotations

import pytest

from src import pipeline
from src.pipeline import TurnOutcome

pytestmark = pytest.mark.unit


def _outcome(status: str, **usage) -> TurnOutcome:
    return TurnOutcome(
        answer_text="text", status=status, plan={"tool": status},
        semantic_query=None, routed_sql=None, route=None, rows_returned=0,
        guardrail_actions=[],
        **usage,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["clarify", "refused", "error"])
async def test_usage_of_the_planner_call_is_on_an_outcome_that_did_not_answer(monkeypatch, status):
    async def body(*_args, _usage_totals, **_kwargs):
        _usage_totals["input"] += 1200   # planner call
        _usage_totals["input"] += 300    # correction call
        _usage_totals["output"] += 90
        return _outcome(status)          # built without usage, as these exits are

    monkeypatch.setattr(pipeline, "_run_turn", body)
    outcome = await pipeline.run_turn("db", "cfg", "conversation", "question", "token")
    assert (outcome.usage_input_tokens, outcome.usage_output_tokens) == (1500, 90)


@pytest.mark.asyncio
async def test_an_answer_that_already_carries_the_totals_is_counted_once(monkeypatch):
    async def body(*_args, _usage_totals, **_kwargs):
        _usage_totals["input"], _usage_totals["output"] = 800, 60
        return _outcome("ok", usage_input_tokens=800, usage_output_tokens=60)

    monkeypatch.setattr(pipeline, "_run_turn", body)
    outcome = await pipeline.run_turn("db", "cfg", "conversation", "question", "token")
    assert (outcome.usage_input_tokens, outcome.usage_output_tokens) == (800, 60)


@pytest.mark.asyncio
async def test_a_turn_refused_before_any_model_call_has_no_usage(monkeypatch):
    async def body(*_args, _usage_totals, **_kwargs):
        return _outcome("refused")

    monkeypatch.setattr(pipeline, "_run_turn", body)
    outcome = await pipeline.run_turn("db", "cfg", "conversation", "question", "token")
    assert (outcome.usage_input_tokens, outcome.usage_output_tokens) == (0, 0)
