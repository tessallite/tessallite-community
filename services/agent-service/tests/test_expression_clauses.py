"""Bug-5349 Phase 2/3 — expression-capable WHERE / HAVING / projection / CASE.

Phase 1 wired structured expressions into the DIMENSION clause. Phase 2/3
extend the same constrained AST into:
  - WHERE / filter: function-on-column, column-to-column, OR / NOT / grouped.
  - Projection / SELECT: derived columns (EXTRACT, DATE_TRUNC, CASE, arithmetic,
    ROUND, CONCAT).
  - HAVING: ratio-of-aggregates, computed aggregate expressions, OR.
  - CASE buckets.
  - compound-step expression filters / projections (D5 shape parity).

These tests pin: parser acceptance of the structured forms, rejection of
unregistered / malformed / wrong-clause expressions, PG-canonical SQL rendering,
legacy flat-filter back-compat (byte-for-byte), the persona-scope security trap
(every base field of every clause's expressions is walked), and plan-dict
round-trip of structured predicates / projections.
"""
from __future__ import annotations

import json

import pytest

from src.tools.spec import parse_tool_call, ToolCallParseError
from src.exec.query import build_sql, enforce_execution_scope
from uuid import UUID

MODEL = "11111111-1111-1111-1111-111111111111"


def _q(measures=("amount",), dimensions=(), **extra):
    body = {
        "model_id": MODEL,
        "measures": list(measures),
        "dimensions": list(dimensions),
        "where": [],
        "having": [],
        "sort": [],
    }
    body.update(extra)
    return parse_tool_call(json.dumps({"query": body}))


# ── WHERE: function-on-column ──────────────────────────────────────────────
def test_where_extract_month_equals_literal():
    call = _q(where=[{
        "left": {"fn": "extract", "args": [{"literal": "month"}, {"field": "business_date"}]},
        "op": "eq", "right": {"literal": 6},
    }])
    assert len(call.where_refs) == 1
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert 'WHERE EXTRACT(MONTH FROM "business_date") = 6' in sql


def test_where_lower_city_equals_literal():
    call = _q(where=[{
        "left": {"fn": "lower", "args": [{"field": "city"}]},
        "op": "eq", "right": {"literal": "cairo"},
    }])
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert 'WHERE LOWER("city") = \'cairo\'' in sql


def test_where_date_trunc_comparison():
    call = _q(where=[{
        "left": {"fn": "date_trunc", "args": [{"literal": "month"}, {"field": "d"}]},
        "op": "gte", "right": {"literal": "2026-01-01"},
    }])
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert 'DATE_TRUNC(\'month\', "d") >= \'2026-01-01\'' in sql


# ── WHERE: column-to-column ────────────────────────────────────────────────
def test_where_column_to_column():
    call = _q(where=[{
        "left": {"field": "settlement_date"}, "op": "gt",
        "right": {"field": "transaction_date"},
    }])
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert 'WHERE "settlement_date" > "transaction_date"' in sql


# ── WHERE: OR / NOT / grouped ──────────────────────────────────────────────
def test_where_or_predicate():
    call = _q(where=[{
        "or": [
            {"left": {"field": "city"}, "op": "eq", "right": {"literal": "cairo"}},
            {"left": {"field": "city"}, "op": "eq", "right": {"literal": "giza"}},
        ],
    }])
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert 'WHERE ("city" = \'cairo\' OR "city" = \'giza\')' in sql


def test_where_not_predicate():
    call = _q(where=[{"not": {"left": {"field": "city"}, "op": "is_null"}}])
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert 'WHERE (NOT "city" IS NULL)' in sql


def test_where_in_and_between():
    call = _q(where=[
        {"left": {"field": "c"}, "op": "in",
         "right": [{"literal": "a"}, {"literal": "b"}]},
        {"left": {"field": "amount"}, "op": "between",
         "right": [{"literal": 10}, {"literal": 20}]},
    ])
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert '"c" IN (\'a\', \'b\')' in sql
    assert '"amount" BETWEEN 10 AND 20' in sql


@pytest.mark.parametrize("literal_type,sql_type", [
    ("timestamp", "TIMESTAMP"), ("timestamptz", "TIMESTAMPTZ"),
])
def test_Bug_10707_typed_time_bounds_survive_plan_round_trip(literal_type, sql_type):
    from src.pipeline import _plan_dict

    bounds = ["2026-09-01 12:00:00", "2026-09-30 12:00:00"]
    if literal_type == "timestamptz":
        bounds = [v + "+02:00" for v in bounds]
    predicate = {"left": {"field": "business_date"}, "op": "between",
                 "right": [{"literal": v, "type": literal_type} for v in bounds]}
    call = _q(where=[predicate])
    plan = _plan_dict(call)["query"]
    assert plan["where"] == [predicate]
    replay = parse_tool_call(json.dumps({"query": plan}))
    sql = build_sql("modely", replay, {"amount": "SUM"})
    assert (f'"business_date" BETWEEN CAST(\'{bounds[0]}\' AS {sql_type}) '
            f'AND CAST(\'{bounds[1]}\' AS {sql_type})') in sql


@pytest.mark.parametrize("node", [
    {"literal": "2026-09-01 12:00:00", "type": "timestamp); DROP TABLE x"},
    {"literal": 7, "type": "timestamp"},
    {"literal": None, "type": "timestamp"},
])
def test_Bug_10707_rejects_invalid_typed_time_literal(node):
    with pytest.raises(ToolCallParseError):
        _q(where=[{"left": {"field": "business_date"}, "op": "gte", "right": node}])


def test_Bug_10707_untyped_timestamp_looking_text_is_unchanged():
    call = _q(where=[{"left": {"field": "description"}, "op": "eq",
                      "right": {"literal": "2026-09-01 12:00:00"}}])
    assert '"description" = \'2026-09-01 12:00:00\'' in build_sql("modely", call, {"amount": "SUM"})


# ── legacy flat filter back-compat (byte-for-byte) ─────────────────────────
def test_legacy_flat_where_unchanged():
    call = _q(where=[{"name": "country_code", "op": "eq", "value": "EG"}])
    assert call.where == [{"name": "country_code", "op": "eq", "value": "EG"}]
    assert call.where_refs == []
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert 'WHERE "country_code" = \'EG\'' in sql


def test_mixed_legacy_and_structured_where():
    call = _q(where=[
        {"name": "country_code", "op": "eq", "value": "EG"},
        {"left": {"fn": "lower", "args": [{"field": "city"}]},
         "op": "eq", "right": {"literal": "cairo"}},
    ])
    sql = build_sql("modelx", call, {"amount": "SUM"})
    # legacy AND-joined first, structured appended.
    assert 'WHERE "country_code" = \'EG\' AND LOWER("city") = \'cairo\'' in sql


# ── WHERE rejection ────────────────────────────────────────────────────────
@pytest.mark.parametrize("clause, entry", [
    ("where", {"name": {"field": "region"}, "op": "eq", "value": "EMEA"}),
    ("where", {"left": {"field": "  "}, "op": "eq", "right": {"literal": "EMEA"}}),
    ("where", {"name": "region", "op": "in", "value": []}),
    ("where", {"name": "region", "op": "in", "value": None}),
    ("where", {"name": "region", "op": "eq"}),
    ("where", {"name": "region", "op": "eq", "value": None}),
    ("where", {"name": "region", "op": ["eq"], "value": "EMEA"}),
    ("where", {"left": {"field": "region"}, "op": "eq", "right": {"literal": None}}),
    ("having", {"name": "amount", "op": "between", "value": [0, None]}),
    ("result_filter", {"name": "amount", "op": "eq", "value": [1]}),
])
def test_invalid_predicates_require_planner_correction(clause, entry):
    with pytest.raises(ToolCallParseError):
        _q(**{clause: [entry]})


@pytest.mark.parametrize("clause, value", [("where", {}), ("having", False), ("result_filter", None)])
def test_invalid_filter_containers_are_not_empty_lists(clause, value):
    with pytest.raises(ToolCallParseError, match=clause):
        _q(**{clause: value})


@pytest.mark.parametrize("name", [{"field": "amount"}, 1, None, "  "])
def test_sort_requires_a_text_field_name(name):
    with pytest.raises(ToolCallParseError, match="sort.*text.*name"):
        _q(sort=[{"name": name}])


@pytest.mark.parametrize("clause", ["where", "having", "result_filter"])
def test_builder_refuses_instead_of_omitting_a_broken_filter(clause):
    call = _q(**{clause: [{"name": "amount", "op": "in", "value": [0]}]})
    getattr(call, clause)[0]["value"].clear()
    with pytest.raises(ToolCallParseError, match="non-empty list"):
        build_sql("sales", call)


def test_where_rejects_unregistered_function():
    with pytest.raises(ToolCallParseError):
        _q(where=[{"left": {"fn": "pg_sleep", "args": [{"literal": 1}]},
                   "op": "eq", "right": {"literal": 1}}])


def test_where_rejects_invalid_op():
    with pytest.raises(ToolCallParseError):
        _q(where=[{"left": {"field": "c"}, "op": "regexp", "right": {"literal": "x"}}])


def test_where_or_requires_two_predicates():
    with pytest.raises(ToolCallParseError):
        _q(where=[{"or": [{"left": {"field": "c"}, "op": "eq", "right": {"literal": 1}}]}])


# ── projection / SELECT derived columns ────────────────────────────────────
def test_projection_extract_column():
    call = _q(dimensions=["country_code"], projections=[
        {"expr": {"fn": "extract", "args": [{"literal": "year"}, {"field": "d"}]},
         "alias": "yr"},
    ])
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert 'EXTRACT(YEAR FROM "d") AS "yr"' in sql
    # projection follows dimensions + measures in the SELECT list.
    assert sql.index('"country_code"') < sql.index('EXTRACT')


def test_projection_arithmetic_and_round():
    call = _q(measures=(), dimensions=["c"], projections=[
        {"expr": {"arith": "mul", "left": {"field": "a"}, "right": {"field": "b"}},
         "alias": "prod"},
        {"expr": {"fn": "round", "args": [{"field": "amount"}, {"literal": 2}]},
         "alias": "amt"},
    ])
    sql = build_sql("modelx", call, {})
    assert '("a" * "b") AS "prod"' in sql
    assert 'ROUND("amount", 2) AS "amt"' in sql


def test_projection_concat():
    call = _q(measures=(), dimensions=["c"], projections=[
        {"expr": {"fn": "concat", "args": [
            {"field": "first"}, {"literal": " "}, {"field": "last"}]},
         "alias": "full_name"},
    ])
    sql = build_sql("modelx", call, {})
    assert 'CONCAT("first", \' \', "last") AS "full_name"' in sql


def test_projection_round_of_sum_aggregate():
    call = _q(measures=(), dimensions=["c"], projections=[
        {"expr": {"fn": "round", "args": [
            {"fn": "sum", "args": [{"field": "amount"}]}, {"literal": 2}]},
         "alias": "total"},
    ])
    sql = build_sql("modelx", call, {})
    assert 'ROUND(SUM("amount"), 2) AS "total"' in sql


# ── CASE expression ────────────────────────────────────────────────────────
def test_projection_case_bucket():
    call = _q(measures=(), dimensions=["c"], projections=[
        {"expr": {"case": [
            {"when": {"left": {"field": "amount"}, "op": "gt", "right": {"literal": 1000}},
             "then": {"literal": "high"}},
            {"when": {"left": {"field": "amount"}, "op": "gt", "right": {"literal": 100}},
             "then": {"literal": "mid"}},
        ], "else": {"literal": "low"}}, "alias": "band"},
    ])
    sql = build_sql("modelx", call, {})
    assert ('CASE WHEN "amount" > 1000 THEN \'high\' '
            'WHEN "amount" > 100 THEN \'mid\' ELSE \'low\' END AS "band"') in sql


def test_case_without_else_renders_no_else():
    call = _q(measures=(), dimensions=["c"], projections=[
        {"expr": {"case": [
            {"when": {"left": {"field": "x"}, "op": "is_not_null"},
             "then": {"literal": 1}}]}, "alias": "flag"},
    ])
    sql = build_sql("modelx", call, {})
    assert 'CASE WHEN "x" IS NOT NULL THEN 1 END AS "flag"' in sql


def test_projection_rejects_unregistered_function():
    with pytest.raises(ToolCallParseError):
        _q(dimensions=["c"], projections=[
            {"expr": {"fn": "evil", "args": [{"field": "x"}]}, "alias": "a"}])


def test_projection_alias_colliding_with_measure_is_deduped():
    # R4 — a projection whose alias equals a selected measure's output column
    # must be suffixed so the SELECT never emits two columns named "amount"
    # (a duplicate key would silently drop one column in the result rows).
    call = _q(measures=("amount",), dimensions=["c"], projections=[
        {"expr": {"fn": "round", "args": [{"field": "amount"}, {"literal": 2}]},
         "alias": "amount"}])
    assert call.projection_refs[0].alias == "amount_2"
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert 'SUM("amount") AS "amount"' in sql
    assert 'ROUND("amount", 2) AS "amount_2"' in sql


def test_projection_default_alias_colliding_with_measure_is_deduped():
    # A bare-field projection's default alias == the field name; if that field
    # is also a selected measure, it must dedupe.
    call = _q(measures=("amount",), dimensions=["c"], projections=[
        {"expr": {"field": "amount"}}])
    # default_alias of {"field":"amount"} is "amount"; measure "amount" is taken.
    assert call.projection_refs[0].alias == "amount_2"


# ── HAVING: ratio-of-aggregates ────────────────────────────────────────────
def test_having_ratio_of_aggregates():
    call = _q(measures=("fees", "amount"), dimensions=["category"], having=[{
        "left": {"arith": "div",
                 "left": {"fn": "sum", "args": [{"field": "fees"}]},
                 "right": {"fn": "sum", "args": [{"field": "amount"}]}},
        "op": "gt", "right": {"literal": 0.5},
    }])
    sql = build_sql("modelx", call, {"fees": "SUM", "amount": "SUM"})
    assert 'HAVING (SUM("fees") * 1.0 / NULLIF(SUM("amount"), 0)) > 0.5' in sql


def test_having_alternate_aggregate():
    call = _q(measures=("amount",), dimensions=["c"], having=[{
        "left": {"fn": "max", "args": [{"field": "amount"}]},
        "op": "gt", "right": {"literal": 1000},
    }])
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert 'HAVING MAX("amount") > 1000' in sql


def test_having_or_predicate():
    call = _q(measures=("amount",), dimensions=["c"], having=[{
        "or": [
            {"left": {"fn": "sum", "args": [{"field": "amount"}]},
             "op": "gt", "right": {"literal": 1000}},
            {"left": {"fn": "sum", "args": [{"field": "amount"}]},
             "op": "lt", "right": {"literal": 10}},
        ],
    }])
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert 'HAVING (SUM("amount") > 1000 OR SUM("amount") < 10)' in sql


def test_having_non_aggregate_rejected():
    # A structured HAVING with no aggregate is rejected — use WHERE instead.
    with pytest.raises(ToolCallParseError):
        _q(measures=("amount",), dimensions=["c"], having=[{
            "left": {"field": "amount"}, "op": "gt", "right": {"literal": 1000}}])


def test_legacy_flat_having_unchanged():
    call = _q(measures=("txn_count",), dimensions=["c"], having=[
        {"name": "txn_count", "op": "gt", "value": 100}])
    assert call.having == [{"name": "txn_count", "op": "gt", "value": 100}]
    assert call.having_refs == []
    sql = build_sql("modelx", call, {"txn_count": "SUM"})
    assert 'HAVING SUM("txn_count") > 100' in sql


# ── field visibility belongs to the router ───────────────────────────────
@pytest.mark.parametrize("clause", ["where", "having", "projection"])
def test_expression_fields_reach_router_binding(clause):
    """Bug-10393: retired local expression name checks; router binds every clause."""
    expression = {"fn": "lower", "args": [{"field": "secret_col"}]}
    if clause == "projection":
        call = _q(projections=[{"expr": expression, "alias": "hidden_alias"}])
    else:
        left = ({"fn": "sum", "args": [{"field": "secret_col"}]}
                if clause == "having" else expression)
        call = _q(**{clause: [{"left": left, "op": "eq", "right": {"literal": 1 if clause == "having" else "x"}}]})
    assert enforce_execution_scope(call, allowed_model_ids={UUID(MODEL)}) == UUID(MODEL)
    assert '"secret_col"' in build_sql("modelx", call, {"amount": "SUM"})












# ── plan-dict round-trip of structured predicates / projections ────────────
def test_structured_where_round_trips_through_plan_replay():
    from src.pipeline import _plan_dict
    original = _q(where=[{
        "left": {"fn": "lower", "args": [{"field": "city"}]},
        "op": "eq", "right": {"literal": "cairo"}}])
    plan = _plan_dict(original)
    replayed = parse_tool_call(json.dumps(plan))
    assert len(replayed.where_refs) == 1
    sql = build_sql("modelx", replayed, {"amount": "SUM"})
    assert 'LOWER("city") = \'cairo\'' in sql


def test_projection_round_trips_through_plan_replay():
    from src.pipeline import _plan_dict
    original = _q(dimensions=["c"], projections=[
        {"expr": {"fn": "round", "args": [{"field": "amount"}, {"literal": 2}]},
         "alias": "amt"}])
    plan = _plan_dict(original)
    assert plan["query"]["projections"] == [
        {"expr": {"fn": "round", "args": [{"field": "amount"}, {"literal": 2}]}, "alias": "amt"}]
    replayed = parse_tool_call(json.dumps(plan))
    sql = build_sql("modelx", replayed, {})
    assert 'ROUND("amount", 2) AS "amt"' in sql


def test_legacy_plan_dict_byte_for_byte_without_expressions():
    from src.pipeline import _plan_dict
    bare = _q(dimensions=["country_code"],
              where=[{"name": "x", "op": "eq", "value": 1}])
    plan = _plan_dict(bare)["query"]
    assert "dimension_exprs" not in plan
    assert "projections" not in plan
    assert plan["where"] == [{"name": "x", "op": "eq", "value": 1}]


# ── compound-step expression filters / projections (D5 parity) ─────────────


def _step_call_like_pipeline(step):
    # Mirror the QueryToolCall the pipeline builds for each compound step. The
    # structured refs MUST flow through (Codex-2) or compound-step
    # filters/projections vanish AND their base fields skip persona scope.
    from src.tools.spec import QueryToolCall
    return QueryToolCall(
        model_id=step.model_id, measures=step.measures, dimensions=step.dimensions,
        where=step.where, having=step.having, sort=step.sort, limit=step.limit,
        limit_explicit=step.limit_explicit, dimension_refs=step.dimension_refs,
        projection_refs=step.projection_refs, where_refs=step.where_refs,
        having_refs=step.having_refs,
    )
