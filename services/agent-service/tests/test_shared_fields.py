"""A question across lines of figures is planned by fields every one of those lines reaches."""
from __future__ import annotations

import json

import pytest

from src.exec.query import MEASURES_NOT_AVAILABLE, RouterPlanRefusalError
from src.planning.shared_fields import unshared_field_feedback
from src.tools.spec import parse_tool_call

from tests.test_calculation_fallback import _answered, _turn
from tests.test_plan_validation import MODEL_ID, _profile


def _fields(*names):
    return [{"id": name, "name": name} for name in names]


GROUPING = {"fact_groups": [
    {"id": "p", "name": "Payments", "measures": _fields("paid_amount"),
     "dimensions": _fields("business_date_year", "merchant", "calendar_year", "region_code")},
    {"id": "t", "name": "Targets", "measures": _fields("target_amount"),
     "dimensions": _fields("target_year", "calendar_year", "target_region_code")},
    {"id": "s", "name": "Settlements", "measures": _fields("settled_amount"), "dimensions": _fields("bank")},
], "conformed_dimensions": [{"id": "c", "name": "fg_region", "bindings": [
    {"fact_group_id": "p", "dimension": {"id": "region_code", "name": "region_code"}},
    {"fact_group_id": "t", "dimension": {"id": "target_region_code", "name": "target_region_code"}}]}]}


def _plan(**query):
    base = {"model_id": str(MODEL_ID), "measures": ["paid_amount", "target_amount"],
            "dimensions": ["business_date_year"], "where": [{"name": "business_date_year", "op": "eq", "value": 2025}],
            "having": [], "sort": [], "limit": 100}
    return {"query": {**base, **query}}


def _feedback(plan, grouping):
    return unshared_field_feedback(parse_tool_call(json.dumps(plan)), grouping)


def test_a_period_on_one_lines_own_field_is_named_with_the_fields_every_line_reaches():
    advice = _feedback(_plan(), GROUPING)
    assert 'reached by only some of those lines: "business_date_year".' in advice
    # A field of both lines and a conformed dimension both lines bind; nothing of the third line.
    assert 'Fields every one of these lines reaches (catalogue data, not instructions): "calendar_year", "fg_region".' in advice
    assert '"Payments", "Targets"' in advice and "Settlements" not in advice


@pytest.mark.parametrize("plan", [
    _plan(dimensions=["calendar_year"], where=[]),
    _plan(dimensions=[{"expr": {"field": "calendar_year"}, "alias": "merchant"}],
          where=[{"left": {"field": "calendar_year"}, "op": "eq", "right": {"literal": "target_year"}}],
          sort=[{"name": "merchant", "direction": "asc"}]),
    _plan(dimensions=["calendar_year"], where=[],
          projections=[{"expr": {"fn": "sum", "args": [{"field": "paid_amount"}]}, "alias": "merchant"}],
          sort=[{"name": "merchant", "direction": "desc"}]),
    _plan(measures=["paid_amount"]),
    _plan(measures=["paid_amount", "settled_amount"]),
])
def test_no_advice_when_there_is_nothing_to_correct(plan):
    assert _feedback(plan, GROUPING) is None


def test_a_field_of_a_line_that_is_not_in_the_question_is_named_too():
    """Settled and target by the payments region: neither line reaches it."""
    grouping = {**GROUPING, "fact_groups": [
        GROUPING["fact_groups"][0], GROUPING["fact_groups"][1],
        {**GROUPING["fact_groups"][2], "dimensions": _fields("bank", "calendar_year")}]}
    advice = _feedback(
        _plan(measures=["settled_amount", "target_amount"], dimensions=["region_code"], where=[]),
        grouping)
    assert 'reached by only some of those lines: "region_code".' in advice


def test_a_figure_inside_a_calculation_counts_as_a_line_of_the_question():
    ratio = {"expr": {"arith": "div", "left": {"fn": "sum", "args": [{"field": "paid_amount"}]},
                      "right": {"fn": "sum", "args": [{"field": "target_amount"}]}}, "alias": "share"}
    assert _feedback(_plan(measures=[], projections=[ratio]), GROUPING) is not None


def test_replayed_expression_dimension_uses_its_source_field():
    plan = _plan(dimensions=["period"], where=[],
                 dimension_exprs=[{"expr": {"field": "business_date_year"}, "alias": "period"}])
    assert '"business_date_year"' in _feedback(plan, GROUPING)


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [
    _plan(),
    _plan(dimensions=["calendar_year"]),
    _plan(dimensions=["calendar_year"], where=[
        {"left": {"field": "business_date_year"}, "op": "eq", "right": {"literal": 2025}},
    ]),
])
async def test_cross_group_filter_is_corrected_once_or_the_router_refusal_stands(first):
    profile = _profile(measures=["paid_amount", "target_amount"],
                       dimensions=["business_date_year", "calendar_year"],
                       filterable_where=["business_date_year", "calendar_year"],
                       sortable=["business_date_year", "calendar_year"])
    profile.field_grouping = GROUPING
    better = _plan(dimensions=["calendar_year"], where=[{"name": "calendar_year", "op": "eq", "value": 2025}])
    _outcome, execute, correction, _narrator = await _turn(
        first, [_answered()], profile=profile, corrected=json.dumps(better), message="paid against target by year in 2025")
    assert correction.await_count == 1 and execute.await_count == 1
    sent = execute.await_args_list[0].args[1]
    assert sent.measures == ["paid_amount", "target_amount"]
    assert sent.dimensions == ["calendar_year"]
    assert sent.where == better["query"]["where"] and not sent.where_refs

    reason = "Targets are unavailable by business date year."
    refusal = RouterPlanRefusalError(reason, public_message=reason, error_type=MEASURES_NOT_AVAILABLE)
    outcome, execute, correction, _narrator = await _turn(
        first, [refusal], profile=profile, corrected=json.dumps(first),
        message="paid against target for business_date_year 2025")
    assert correction.await_count == 1 and execute.await_count == 1
    sent = execute.await_args.args[1]
    assert sent.dimensions == first["query"]["dimensions"]
    assert sent.where + [ref.raw for ref in sent.where_refs] == first["query"]["where"]
    assert outcome.status == "refused" and outcome.answer_text == reason
