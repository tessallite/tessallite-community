"""A declined calculation that is only a column to show falls back to its figures, with a fixed notice."""
from __future__ import annotations

import json
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.exec.query import QueryExecution, RouterPlanRefusalError
from src.pipeline import SENSITIVE_RESULT_NOTICE, run_turn
from src.planning.calculation_fallback import notice_with_reason, parts_plan

from tests.test_plan_validation import MODEL_ID, _bundle, _profile

COLUMN = uuid.uuid4()
RATIO = {"expr": {"arith": "div", "left": {"fn": "sum", "args": [{"field": "revenue"}]},
                  "right": {"fn": "sum", "args": [{"field": "cost"}]}}, "alias": "ratio"}


def _plan(**overrides):
    query = {"model_id": str(MODEL_ID), "measures": [], "dimensions": ["country"],
             "where": [{"name": "country", "op": "in", "value": ["DE", "FR"]}],
             "having": [], "sort": [{"name": "country", "direction": "asc"}], "limit": 5,
             "projections": [RATIO]}
    query.update(overrides)
    return {"query": query}


def test_the_calculated_column_is_replaced_by_its_measures_and_the_question_is_kept():
    plan = _plan()
    assert parts_plan(plan, ["revenue", "cost", "margin"]) == {"query": {
        **plan["query"],
        "projections": [{"expr": {"fn": "sum", "args": [{"field": "revenue"}]}, "alias": "revenue"},
                        {"expr": {"fn": "sum", "args": [{"field": "cost"}]}, "alias": "cost"}],
    }}


def test_each_figure_keeps_the_aggregation_the_calculation_asked_it_with():
    """A rounded ratio of two averages falls back to the two averages, never to totals."""
    average = lambda name: {"fn": "avg", "args": [{"field": name}]}  # noqa: E731
    rounded = {"expr": {"fn": "round", "args": [
        {"arith": "div", "left": average("revenue"), "right": average("cost")}, {"literal": 2}]}, "alias": "ratio"}
    query = parts_plan(_plan(projections=[rounded]), ["revenue", "cost"])["query"]
    assert query["measures"] == []
    assert query["projections"] == [{"expr": average("revenue"), "alias": "revenue"},
                                    {"expr": average("cost"), "alias": "cost"}]
    # One measure asked with two aggregations gives two figures, each named.
    spread = {"expr": {"arith": "sub", "left": {"fn": "max", "args": [{"field": "revenue"}]},
                       "right": {"fn": "min", "args": [{"field": "revenue"}]}}, "alias": "spread"}
    assert [item["alias"] for item in parts_plan(_plan(projections=[spread]), ["revenue"])["query"]["projections"]] == [
        "revenue", "min_revenue"]
    # A calculation inside an aggregate cannot be asked again as its figures: the refusal stands.
    product = {"expr": {"arith": "div", "left": {"fn": "sum", "args": [
        {"arith": "mul", "left": {"field": "revenue"}, "right": {"field": "cost"}}]},
        "right": {"fn": "sum", "args": [{"field": "margin"}]}}, "alias": "ratio"}
    assert parts_plan(_plan(projections=[product]), ["revenue", "cost", "margin"]) is None
    # A measure named without an aggregation keeps the one it is defined with.
    bare = {"expr": {"arith": "sub", "left": {"field": "revenue"}, "right": {"field": "cost"}}, "alias": "gap"}
    assert parts_plan(_plan(projections=[bare]), ["revenue", "cost"])["query"]["measures"] == ["revenue", "cost"]


@pytest.mark.parametrize("deciding", [
    {"sort": [{"name": "ratio", "direction": "desc"}], "limit": 3},
    {"having": [{"name": "ratio", "op": "gt", "value": 0.95}]},
    {"having": [{"left": RATIO["expr"], "op": "gt", "right": {"literal": 0.95}}]},
    {"projections": [{"expr": {"fn": "rank", "args": [], "over": {"order_by": [RATIO["expr"]]}}, "alias": "position"}]},
])
def test_a_calculation_that_decides_the_rows_or_their_rank_has_no_fallback(deciding):
    assert parts_plan(_plan(**deciding), ["revenue", "cost"]) is None


REASON = "Across these measures, use at most one arithmetic calculated column."
NOTICE = notice_with_reason(REASON)


def _declined(reason: str = REASON):
    return RouterPlanRefusalError(f"Query rejected by router (HTTP 422): {reason}",
                                  public_message=reason, error_type="composed_query_unsupported")


async def _turn(plan, execute_side_effect, *, tagged=frozenset(), profile=None, corrected=None,
                message="revenue to cost ratio by country"):
    adapter = AsyncMock()
    adapter.complete = AsyncMock(return_value=json.dumps(plan))
    adapter.last_usage = {"input_tokens": 1, "output_tokens": 1}
    cfg = types.SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4(), judge_mode="async",
                                safety_policy="", max_query_complexity=0)
    conversation = types.SimpleNamespace(id=uuid.uuid4(), persona_id=None, pinned_model_id=None)
    execute = AsyncMock(side_effect=execute_side_effect)
    correction = AsyncMock(return_value=corrected)
    narrator = AsyncMock(return_value="Germany and France are listed.")
    with patch("src.pipeline.assemble_prompt", AsyncMock(return_value=_bundle(profile or _profile(measures=["revenue", "cost"])))), \
         patch("src.pipeline.resolve_agent_llm_failover_configs", AsyncMock(return_value=[
             types.SimpleNamespace(provider="test", model_name="planner", timeout_seconds=30)])), \
         patch("src.pipeline.build_adapter", return_value=adapter), \
         patch("src.pipeline.RetryingAdapter", side_effect=lambda a: a), \
         patch("src.pipeline.check_budget", AsyncMock(return_value=None)), \
         patch("src.pipeline._attempt_tool_call_correction", correction), \
         patch("src.pipeline.execute_query", execute), \
         patch("shared.semantic.ai_disclosure.tagged_column_ids", AsyncMock(return_value=set(tagged))), \
         patch("src.pipeline.narrate_answer", narrator), \
         patch("src.pipeline.narrate_answer_stream", narrator), \
         patch("src.pipeline.apply_output_guardrails",
               side_effect=lambda _cfg, text: types.SimpleNamespace(text=text, actions=[])), \
         patch("src.pipeline.build_citations", AsyncMock(return_value=[])):
        db = AsyncMock()
        db.execute.return_value = MagicMock(**{"all.return_value": [(MODEL_ID, COLUMN)]})
        outcome = await run_turn(db=db, cfg=cfg, conversation=conversation,
                                 user_message=message, jwt_token="token")
    return outcome, execute, correction, narrator


def _answered():
    rows = [{"country": "DE", "revenue": 10, "cost": 4}]
    return QueryExecution(
        sql="SELECT governed", columns=["country", "revenue", "cost"], rows=rows, governed_rows=rows,
        bound_field_ids=[str(COLUMN)], rows_returned=1, route_type="composite",
        bound_source_columns=[{"model_id": str(MODEL_ID), "column_id": str(COLUMN)}],
        routed_sql=None, aggregate_id=None, pocket_id=None, execution_ms=1,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [
    REASON,
    "Cannot compute {revenue} / {cost} with {notice}.",
])
async def test_the_parts_are_shown_with_the_notice_and_no_other_plan_is_asked_for(reason):
    notice = notice_with_reason(reason)
    outcome, execute, correction, narrator = await _turn(_plan(), [_declined(reason), _answered()])
    assert outcome.status == "ok"
    assert outcome.calculation_notice == notice
    assert outcome.answer_text == f"{notice}\n\nGermany and France are listed."
    assert outcome.answer_text.count(notice) == 1
    assert execute.await_count == 2 and correction.await_count == 0
    asked = execute.await_args_list[1].args[1]
    # The two figures, with the aggregation the calculation asked them with.
    assert [ref.render_select() for ref in asked.projection_refs] == [
        'SUM("revenue") AS "revenue"', 'SUM("cost") AS "cost"']
    assert asked.measures == [] and asked.limit == 5
    narration_system = narrator.await_args.args[1]
    assert narration_system.startswith("narration")
    assert notice in narration_system
    assert "do not state the calculation" in narration_system


@pytest.mark.asyncio
async def test_a_declined_calculation_that_ranks_the_rows_is_refused_as_it_is():
    plan = _plan(sort=[{"name": "ratio", "direction": "desc"}], limit=3)
    outcome, execute, correction, _narrator = await _turn(plan, [_declined()])
    assert outcome.status == "refused"
    assert outcome.answer_text == "Across these measures, use at most one arithmetic calculated column."
    assert execute.await_count == 1 and correction.await_count == 0


@pytest.mark.asyncio
async def test_the_notice_is_shown_when_a_sensitive_result_gets_no_summary():
    outcome, _execute, _correction, narrator = await _turn(
        _plan(), [_declined(), _answered()], tagged={COLUMN})
    assert outcome.answer_text == f"{NOTICE}\n\n{SENSITIVE_RESULT_NOTICE}"
    assert narrator.await_count == 0


def test_the_notice_names_the_agent_as_the_documentation_does_and_ends_with_the_services_reason():
    assert NOTICE == (
        "The governed query service could not make this calculation. The Tessallite conversational agent is "
        "not allowed to calculate figures itself, because it could make mistakes. Here are the figures you "
        "can use to work out the calculation you asked for.\n\n"
        "The query service answered: Across these measures, use at most one arithmetic calculated column.")
