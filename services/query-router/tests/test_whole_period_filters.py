"""A whole-month date window is answered by an aggregate of years and months.

Every question goes through the real binder, matcher and rewriters. The model is
the shop model of ``test_bug_10957_inventory_never_changes_answers`` with a sale
calendar whose levels declare their key format.

Test escape: the assistant rewrote its own plan, so only its questions were
covered, and no test asked the router for the date window itself. Guard: this
file and ``test_routes_give_the_same_answer_real_postgres``. Tier: T3.
"""
from __future__ import annotations

import copy
import types
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

import test_bug_10957_inventory_never_changes_answers as shop
from conftest import make_agg_col, make_aggregate
from label_ids import label_id
from src.ir.logical_query import LogicalFilter
from src.parsing.sql_parser import parse_sql_to_ir
from src.routing.aggregate_population import invalidate_aggregate_population_cache
from src.routing.router import route_query
from src.routing.whole_period_filters import whole_month_queries
from src.security import CompiledPredicate
from src.security.persona_gate import bind_query_with_persona_surface, merge_default_filters

pytestmark = pytest.mark.unit


def whole_month_query(bound):
    """The equivalent that is tried first, or None."""
    return next(iter(whole_month_queries(bound)), None)

_EXTRA = {
    "yr": "integer", "mon": "integer", "mon_name": "text", "period": "integer",
    "fiscal_mon": "integer", "sold_at": "timestamp",
}


def _level(unit, name, encoding):
    column = next(cid for cid, (column, _type) in shop._COLUMNS.items() if column == name)
    return {
        "id": label_id(f"l-{name}"), "name": name, "ordinal": 0, "time_unit": unit,
        "key_attribute_source": "physical_column", "key_attribute_id": column,
        "key_encoding": encoding,
    }


def _calendar(name, *levels, built_on="c-date", calendar_type="standard"):
    return {
        "id": label_id(f"h-{name}"), "name": name, "dimension_kind": "time",
        "calendar_type": calendar_type, "fiscal_year_start_month": None,
        "date_config": {"source_attribute_id": label_id(built_on),
                        "source_attribute_source": "physical_column"},
        "levels": list(levels),
    }


@pytest.fixture(autouse=True)
def _model(monkeypatch):
    # The matcher keeps a deployed model's fields per version; this model has
    # more fields than the shop model it is built from, under the same version.
    invalidate_aggregate_population_cache()
    monkeypatch.setattr(shop, "_COLUMNS", {
        **shop._COLUMNS,
        **{label_id(f"c-{name}"): (name, dtype) for name, dtype in _EXTRA.items()},
    })
    monkeypatch.setattr(shop, "DIMENSIONS", [
        *shop.DIMENSIONS, *(shop._dim(name, label_id(f"c-{name}")) for name in _EXTRA),
    ])
    _use(monkeypatch, _calendar(
        "sales", _level("year", "yr", "year_integer"), _level("month", "mon", "month_integer"),
    ))
    yield
    invalidate_aggregate_population_cache()


def _use(monkeypatch, *calendars):
    monkeypatch.setattr(shop, "_HIERARCHIES", list(calendars))


def _aggregate(monkeypatch, *grain):
    total = shop._BY_NAME["total"]
    aggregate = make_aggregate(
        list(grain), [make_agg_col(total, "sum")],
        agg_id="agg-months", physical_table_name="agg_months", target_schema="main",
    )
    held = [*aggregate.grain, *(column.physical_col_name for column in aggregate.columns)]
    monkeypatch.setattr(shop, "_catalogue", lambda statement, params: (
        held if "information_schema.columns" in statement else [1]
    ))
    return aggregate


def _question(window, group="region"):
    return f"SELECT {group}, SUM(total) AS v FROM shop WHERE {window} GROUP BY {group}"


def _where(decision):
    return decision.rewritten_query.split("WHERE", 1)[1].split("GROUP BY", 1)[0].strip()


Q1 = "sale_date BETWEEN '2025-01-01' AND '2025-03-31'"


@pytest.mark.parametrize("window", [
    Q1,
    "sale_date BETWEEN DATE '2025-01-01' AND DATE '2025-03-31'",
    "sale_date >= '2025-01-01' AND sale_date < '2025-04-01'",
    "sale_date >= '2025-01-01' AND sale_date <= '2025-03-31'",
])
async def test_a_whole_month_window_is_answered_by_the_monthly_aggregate(monkeypatch, window):
    aggregate = _aggregate(monkeypatch, "region", "yr", "mon")
    decision = await shop._route(_question(f"{window} AND region <> 'US'"), aggregates=[aggregate])
    assert decision.route_type == "aggregate", (decision.reason, decision.aggregate_skipped_reasons)
    where = _where(decision)
    assert "sale_date" not in where
    assert '"yr" = 2025' in where and '"mon" IN (1, 2, 3)' in where and "'US'" in where


async def test_a_window_over_the_year_boundary_pairs_each_month_with_its_year(monkeypatch):
    aggregate = _aggregate(monkeypatch, "region", "yr", "mon")
    decision = await shop._route(
        _question("sale_date BETWEEN '2024-11-01' AND '2025-01-31'"), aggregates=[aggregate],
    )
    assert decision.route_type == "aggregate", (decision.reason, decision.aggregate_skipped_reasons)
    first, second = _where(decision).split(" OR ")
    assert "2024" in first and "(11, 12)" in first
    assert "2025" in second and '"mon" = 1' in second


async def test_a_condition_that_only_the_statement_holds_is_kept(monkeypatch):
    aggregate = _aggregate(monkeypatch, "period", "yr", "mon")
    window = "sale_date BETWEEN '2024-12-01' AND '2025-01-31' AND (period = 1 OR period = 5)"
    decision = await shop._route(_question(window, "yr"), aggregates=[aggregate])
    assert decision.route_type == "aggregate", (decision.reason, decision.aggregate_skipped_reasons)
    where = _where(decision)
    assert '"period" = 1 OR "period" = 5' in where and "2024" in where and "2025" in where
    assert "sale_date" not in where


@pytest.mark.parametrize(("window", "calendars"), [
    # Not whole months, or not plain days.
    ("sale_date BETWEEN '2025-01-01' AND '2025-03-30'", None),
    ("sale_date BETWEEN '2025-01-02' AND '2025-03-31'", None),
    ("sale_date > '2025-01-01' AND sale_date < '2025-04-01'", None),
    ("sale_date >= '2025-01-01'", None),
    ("sale_date BETWEEN TIMESTAMP '2025-01-01 12:00:00' AND DATE '2025-03-31'", None),
    ("sale_date BETWEEN '2025-01-01 00:00:00' AND '2025-03-31 00:00:00'", None),
    # A timestamp has times inside its last day.
    ("sold_at BETWEEN '2025-01-01' AND '2025-03-31'", [("sold_at", "standard")]),
    # Another condition on a date, on the same date or on a period key.
    (f"{Q1} AND ship_date = '2025-01-31'", None),
    (f"{Q1} AND sale_date <> '2025-02-01'", None),
    (f"{Q1} AND mon = 2", None),
    (f"{Q1} AND (mon = 2 OR yr = 2025)", None),
    # The period keys follow another calendar or another date.
    (Q1, [("date", "fiscal")]),
    (Q1, [("ship", "standard")]),
])
async def test_other_windows_keep_the_source_and_the_date_filter(monkeypatch, window, calendars):
    if calendars is not None:
        (built_on, calendar_type), = calendars
        _use(monkeypatch, _calendar(
            "sales", _level("year", "yr", "year_integer"), _level("month", "mon", "month_integer"),
            built_on=f"c-{built_on}", calendar_type=calendar_type,
        ))
    aggregate = _aggregate(monkeypatch, "region", "yr", "mon")
    plain = await shop._route(_question(window))
    decision = await shop._route(_question(window), aggregates=[aggregate])
    assert decision.route_type == "source"
    assert decision.rewritten_query == plain.rewritten_query


async def test_the_source_runs_the_callers_date_filter_when_no_aggregate_fits(monkeypatch):
    aggregate = _aggregate(monkeypatch, "city", "yr", "mon")
    decision = await shop._route(_question(Q1), aggregates=[aggregate])
    assert decision.route_type == "source"
    assert "sale_date" in _where(decision) and "mon" not in _where(decision)


@pytest.mark.parametrize(("levels", "keys"), [
    ([("month", "period", "year_month_integer")], [("period", "in", [202412, 202501])]),
    # A month that repeats every year needs its year; a level needs a format
    # that fits its unit and type.
    ([("month", "mon", "month_integer")], None),
    ([("month", "period", None)], None),
    ([("month", "period", "year_month_text")], None),
    ([("month", "period", "year_integer")], None),
])
async def test_only_declared_keys_name_the_months(monkeypatch, levels, keys):
    _use(monkeypatch, _calendar("sales", *(_level(*level) for level in levels)))
    bound, _db = await shop._bound(_question("sale_date BETWEEN '2024-12-01' AND '2025-01-31'"))
    found = whole_month_query(bound)
    assert (found and [
        (item.dimension_name, item.operator, item.value) for item in found[0].resolved_filters
    ]) == keys
    assert [item.dimension_name for item in bound.resolved_filters] == ["sale_date"]


async def test_month_names_serve_one_year_and_stay_on_the_source_over_two(monkeypatch):
    """Text keys of two years need an OR, which the matcher does not admit."""
    _use(monkeypatch, _calendar(
        "sales", _level("year", "yr", "year_integer"), _level("month", "mon_name", "month_abbr_en"),
    ))
    aggregate = _aggregate(monkeypatch, "region", "yr", "mon_name")
    one = await shop._route(_question(Q1), aggregates=[aggregate])
    assert one.route_type == "aggregate" and "IN ('Jan', 'Feb', 'Mar')" in _where(one)
    two = await shop._route(
        _question("sale_date BETWEEN '2024-12-01' AND '2025-01-31'"), aggregates=[aggregate],
    )
    assert two.route_type == "source" and "sale_date" in _where(two)


@pytest.mark.parametrize(("grain", "field"), [
    (("region", "period"), "period"), (("region", "yr", "mon"), "mon"),
])
async def test_two_calendars_serve_the_aggregate_of_either(monkeypatch, grain, field):
    """Both name the same months, so neither may keep the other's aggregate unused."""
    _use(
        monkeypatch,
        _calendar("packed", _level("month", "period", "year_month_integer")),
        _calendar("split", _level("year", "yr", "year_integer"), _level("month", "mon", "month_integer")),
    )
    aggregate = _aggregate(monkeypatch, *grain)
    decision = await shop._route(_question(Q1), aggregates=[aggregate])
    assert decision.route_type == "aggregate", (decision.reason, decision.aggregate_skipped_reasons)
    assert f'"{field}" IN (' in _where(decision) and "sale_date" not in _where(decision)


async def test_the_period_the_question_shows_is_tried_first(monkeypatch):
    _use(
        monkeypatch,
        _calendar("split", _level("year", "yr", "year_integer"), _level("month", "mon", "month_integer")),
        _calendar("packed", _level("month", "period", "year_month_integer")),
    )
    shown, _db = await shop._bound(_question(Q1, "period"))
    query, _plan = whole_month_query(shown)
    assert [item.dimension_name for item in query.resolved_filters] == ["period"]


async def test_calendars_that_say_the_same_agree_and_contradictory_ones_do_not(monkeypatch):
    split = [_level("year", "yr", "year_integer"), _level("month", "mon", "month_integer")]
    _use(monkeypatch, _calendar("one", *split), _calendar("two", *split))
    bound, _db = await shop._bound(_question(Q1))
    assert whole_month_query(bound) is not None
    _use(
        monkeypatch, _calendar("one", *split),
        _calendar("two", _level("month", "mon", "year_month_integer")),
    )
    bound, _db = await shop._bound(_question(Q1))
    assert whole_month_query(bound) is None


async def test_a_time_comparison_keeps_its_date_window():
    bound, _db = await shop._bound(
        f"SELECT sale_month, total_ytd FROM shop WHERE {Q1} GROUP BY sale_month",
    )
    assert whole_month_query(bound) is None


async def _bound_for_persona(allowed, default_filters=None):
    model = types.SimpleNamespace(
        id=label_id("m1"), slug="shop", display_name="shop",
        deployed_version_id="v1", deploy_epoch=0, project=None,
    )
    persona = types.SimpleNamespace(
        id=label_id("persona"), model_id=label_id("m1"), name="Reader",
        included_measure_ids=[label_id("m-total")],
        included_dimension_ids=[label_id(f"d-{name}") for name in allowed],
        included_hierarchy_ids=[], default_filters=default_filters or {},
    )
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shop._shape())),
    ):
        bound = await bind_query_with_persona_surface(
            parse_sql_to_ir(_question(Q1), str(label_id("m1"))), shop._FakeDB(), persona=persona,
        )
    return bound, persona


async def test_a_persona_without_the_month_field_has_no_equivalent_query():
    bound, _persona = await _bound_for_persona(["region", "sale_date", "yr", "mon"])
    assert whole_month_query(bound) is not None
    bound, _persona = await _bound_for_persona(["region", "sale_date", "yr"])
    assert whole_month_query(bound) is None


async def test_the_filter_of_a_persona_is_never_replaced():
    allowed = ["region", "sale_date", "yr", "mon"]
    bound, persona = await _bound_for_persona(allowed, {str(label_id("d-region")): "EU"})
    merge_default_filters(persona, bound)
    query, _plan = whole_month_query(bound)
    assert LogicalFilter("region", "eq", "EU", mandatory=True) in query.resolved_filters

    window = {str(label_id("d-sale_date")): {"between": ["2025-01-01", "2025-01-31"]}}
    bound, persona = await _bound_for_persona(allowed, window)
    merge_default_filters(persona, bound)
    assert whole_month_query(bound) is None
    bound.resolved_filters = [item for item in bound.resolved_filters if item.mandatory]
    assert whole_month_query(bound) is None


@pytest.mark.parametrize(("grain", "route"), [
    (("region", "city", "yr", "mon"), "aggregate"), (("city", "yr", "mon"), "source"),
])
async def test_a_row_secured_reader_gets_the_same_window(monkeypatch, grain, route):
    """The security condition is added to the monthly aggregate as to any other;
    an aggregate without the security field is not used."""
    compiled = CompiledPredicate(
        sql_expression="\"main\".\"shop_fact\".\"region\" = 'EU'", active_rule_ids=("rule",),
        security_dimension_columns=("region",),
        security_dimension_bindings=(("region", "region", "main.shop_fact"),),
    )
    aggregate = _aggregate(monkeypatch, *grain)
    bound, db = await shop._bound(_question(Q1, "city"))
    with (
        patch("src.routing.aggregate_matcher.load_active_aggregates", AsyncMock(return_value=[aggregate])),
        patch("src.routing.aggregate_matcher.load_inactive_aggregates", AsyncMock(return_value=[])),
        patch("src.semantic.snapshot_resolver.resolve_deployed_shape",
              AsyncMock(return_value=bound.deployed_shape)),
    ):
        decision = await route_query(bound, db, row_security=compiled)
    assert decision.route_type == route, decision.reason
    where = _where(decision)
    assert "'EU'" in where
    assert ("sale_date" in where) is (route == "source")
    assert ('"mon" IN (1, 2, 3)' in where) is (route == "aggregate")


async def test_an_aggregate_with_other_rows_than_the_question_is_not_used(monkeypatch):
    """The period keys can sit on a table whose join drops rows of the question."""
    aggregate = _aggregate(monkeypatch, "region", "yr", "mon")
    with patch(
        "src.routing.whole_period_filters.AggregatePopulationChecker.proven",
        AsyncMock(return_value=(False, "population")),
    ):
        decision = await shop._route(_question(Q1), aggregates=[aggregate])
    assert decision.route_type == "source" and "sale_date" in _where(decision)


async def test_the_callers_query_is_not_changed():
    bound, _db = await shop._bound(_question("sale_date BETWEEN '2024-11-01' AND '2025-01-31'"))
    before = copy.deepcopy((bound.logical_query, bound.resolved_filters, bound.where_referenced_dimensions))
    assert whole_month_query(bound) is not None
    assert (bound.logical_query, bound.resolved_filters, bound.where_referenced_dimensions) == before


async def test_a_structured_request_across_years_is_answered_by_the_aggregate(monkeypatch):
    """A request without SQL text (Excel fields, date objects) has no statement
    to change, and its history label is never read as one."""
    from src.ir.logical_query import set_history_text

    aggregate = _aggregate(monkeypatch, "region", "yr", "mon")
    bound, _db = await shop._bound(_question(Q1))
    bound.resolved_filters = [
        LogicalFilter("sale_date", "between", (date(2024, 12, 1), date(2025, 1, 31))),
    ]
    set_history_text(bound.logical_query, "pivot of sales WHERE (")
    query, _plan = whole_month_query(bound)
    from src.rewrite.aggregate import rewrite_for_aggregate

    where = rewrite_for_aggregate(query, aggregate, target_dialect="postgres").split("WHERE", 1)[1]
    assert "2024" in where and " OR " in where and "sale_date" not in where
