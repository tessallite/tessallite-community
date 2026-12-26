"""Bug-5349 Phase 1 — expression-capable dimensions.

The conversational agent can now emit structured function expressions in the
dimension clause (SELECT / GROUP BY / ORDER BY): a grain shorthand
({"name":..,"grain":..}) that becomes DATE_TRUNC, and a general scalar
expression object, both constrained to a central PostgreSQL built-in registry.

These tests pin: parser acceptance of legacy + grained + expression forms,
rejection of unregistered / aggregate / malformed expressions, PG-canonical SQL
rendering, the trend-floor and persona-scope traps (R1/R2), alias collision
safety (R4), byte-for-byte legacy SQL (R5), and the grain-preserving plan dict.
"""
from __future__ import annotations

import json

import pytest

from src.tools.spec import parse_tool_call, ToolCallParseError, QueryToolCall
from src.exec.query import (
    build_sql,
    effective_limit,
    _has_date_dimension,
    enforce_execution_scope,
)
from uuid import UUID

MODEL = "11111111-1111-1111-1111-111111111111"


def _q(dimensions, measures=("amount",), **extra):
    body = {
        "model_id": MODEL,
        "measures": list(measures),
        "dimensions": dimensions,
        "where": [],
        "having": [],
        "sort": [],
    }
    body.update(extra)
    return parse_tool_call(json.dumps({"query": body}))


# ── parser acceptance ──────────────────────────────────────────────────────
def test_parser_accepts_legacy_string_dimensions():
    call = _q(["business_date"])
    assert call.dimensions == ["business_date"]
    assert len(call.dimension_refs) == 1
    assert call.dimension_refs[0].is_bare is True
    assert call.dimension_refs[0].base_fields == ("business_date",)


def test_parser_accepts_grain_shorthand():
    call = _q([{"name": "business_date", "grain": "month"}])
    # `dimensions` carries the generated alias; the ref carries the AST.
    assert call.dimensions == ["business_date_month"]
    ref = call.dimension_refs[0]
    assert ref.is_bare is False
    assert ref.is_date_fn is True
    assert ref.base_fields == ("business_date",)


def test_parser_accepts_scalar_expression_object():
    call = _q([{"expr": {"fn": "lower", "args": [{"field": "city"}]}}])
    assert call.dimensions == ["city_lower"]  # deterministic default alias
    assert call.dimension_refs[0].base_fields == ("city",)


def test_parser_accepts_explicit_alias():
    call = _q([{"expr": {"fn": "upper", "args": [{"field": "city"}]}, "alias": "CITY"}])
    assert call.dimensions == ["CITY"]


# ── parser rejection ───────────────────────────────────────────────────────
def test_parser_rejects_unregistered_function():
    with pytest.raises(ToolCallParseError):
        _q([{"expr": {"fn": "pg_sleep", "args": [{"literal": 5}]}}])


def test_parser_rejects_aggregate_as_dimension():
    # An aggregate is not a valid grouping dimension (clause restriction).
    with pytest.raises(ToolCallParseError):
        _q([{"expr": {"fn": "sum", "args": [{"field": "amount"}]}, "alias": "s"}])


def test_parser_rejects_invalid_grain():
    with pytest.raises(ToolCallParseError):
        _q([{"name": "business_date", "grain": "fortnight"}])


def test_parser_rejects_bad_date_trunc_unit():
    with pytest.raises(ToolCallParseError):
        _q([{"expr": {"fn": "date_trunc",
                      "args": [{"literal": "fortnight"}, {"field": "business_date"}]}}])


def test_parser_rejects_unknown_node_keys():
    with pytest.raises(ToolCallParseError):
        _q([{"expr": {"column": "city"}}])


def test_parser_rejects_wrong_arity():
    with pytest.raises(ToolCallParseError):
        _q([{"expr": {"fn": "lower", "args": [{"field": "a"}, {"field": "b"}]}}])




# ── SQL rendering ──────────────────────────────────────────────────────────
def test_build_sql_emits_date_trunc_in_all_clauses():
    call = _q([{"name": "business_date", "grain": "month"}])
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert 'DATE_TRUNC(\'month\', "business_date") AS "business_date_month"' in sql
    assert 'GROUP BY DATE_TRUNC(\'month\', "business_date")' in sql
    assert 'ORDER BY DATE_TRUNC(\'month\', "business_date") ASC' in sql


def test_build_sql_sort_on_grained_base_column_orders_by_the_grain():
    # Bug-10063: the plan for "trend of base amount in the last 13 months
    # broken by city" grouped by {"name":"business_date","grain":"month"} but
    # sorted by the raw "business_date". ORDER BY "business_date" is not in
    # GROUP BY, so PostgreSQL rejected the whole query ("must appear in the
    # GROUP BY clause") and the user saw a generic refusal.
    call = _q(
        [{"name": "business_date", "grain": "month"}, "city_name"],
        measures=("base_amount",),
        sort=[{"name": "business_date", "direction": "asc"}],
    )
    sql = build_sql("modely", call, {"base_amount": "SUM"})
    assert 'ORDER BY DATE_TRUNC(\'month\', "business_date") ASC' in sql
    assert 'ORDER BY "business_date"' not in sql


def test_build_sql_sort_on_base_column_shared_by_two_grains_orders_by_both():
    call = _q(
        [{"name": "business_date", "grain": "year"},
         {"name": "business_date", "grain": "month"}, "city_name"],
        measures=("base_amount",),
        sort=[{"name": "business_date", "direction": "desc"}],
    )
    sql = build_sql("modely", call, {"base_amount": "SUM"})
    assert ('ORDER BY DATE_TRUNC(\'year\', "business_date") DESC, '
            'DATE_TRUNC(\'month\', "business_date") DESC') in sql


def test_build_sql_sort_on_selected_bare_dimension_is_unchanged():
    # A sort that names a selected alias or measure is rendered as before.
    call = _q(
        [{"name": "business_date", "grain": "month"}, "city_name"],
        measures=("base_amount",),
        sort=[{"name": "city_name", "direction": "asc"},
              {"name": "base_amount", "direction": "desc"}],
    )
    sql = build_sql("modely", call, {"base_amount": "SUM"})
    assert 'ORDER BY "city_name" ASC, "base_amount" DESC' in sql


def test_window_on_grained_base_column_uses_the_grain():
    # Bug-13441: growth by month grouped by the month of the date while the
    # window named the date itself, which the source refused.
    month = 'DATE_TRUNC(\'month\', "business_date")'
    over = {"partition_by": [{"field": "city_name"}],
            "order_by": [{"expr": {"field": "business_date"}}]}
    amount = {"fn": "sum", "args": [{"field": "base_amount"}]}
    call = _q(
        [{"name": "business_date", "grain": "month"}, "city_name"],
        measures=("base_amount",),
        projections=[
            {"alias": "change", "expr": {"arith": "sub", "left": amount,
             "right": {"fn": "lag", "args": [amount], "over": over}}},
            {"alias": "compared_with", "expr": {
                "fn": "lag", "args": [{"field": "business_date"}], "over": over}},
        ],
    )
    sql = build_sql("modely", call, {"base_amount": "SUM"})
    window = f'OVER (PARTITION BY "city_name" ORDER BY {month} ASC)'
    assert f'(SUM("base_amount") - LAG(SUM("base_amount")) {window}) AS "change"' in sql
    assert f'LAG({month}) {window} AS "compared_with"' in sql


def test_grained_dimension_values_are_rendered_as_periods():
    """DATE_TRUNC labels replace timestamps; the owner now requires one diagnostic rule."""
    from src.exec.query import format_grained_dimension_values

    call = _q([{"name": "business_date", "grain": "month"}, "city_name"], measures=("base_amount",))
    rows = [
        {"business_date_month": "2025-09-01T00:00:00Z", "city_name": "London", "base_amount": "1"},
        {"business_date_month": "2025-10-01T00:00:00+00:00", "city_name": "London", "base_amount": "2"},
        {"business_date_month": "2025-11-01", "city_name": "London", "base_amount": "3"},
    ]
    disclosures = []
    out = format_grained_dimension_values(call, rows, disclosures)
    assert [r["business_date_month"] for r in out] == ["2025-09", "2025-10", "2025-11"]
    # Untouched: the bare dimension, the measure, and the caller's rows.
    assert out[0]["city_name"] == "London" and out[0]["base_amount"] == "1"
    assert rows[0]["business_date_month"] == "2025-09-01T00:00:00Z"
    assert disclosures == [
        "values business_date_month are labelled as Month for presentation",
    ]


def test_grained_dimension_keeps_matching_label_without_diagnostic_note():
    """The owner requires no note when the returned value already is the label."""
    from src.exec.query import format_grained_dimension_values

    call = _q([{"name": "business_date", "grain": "month"}], measures=("base_amount",))
    disclosures = []
    rows = [{"business_date_month": "2025-09", "base_amount": "1"}]
    assert format_grained_dimension_values(call, rows, disclosures) == rows
    assert disclosures == []


def test_grained_dimension_values_by_grain():
    from src.exec.query import format_grained_dimension_values

    def one(grain, value):
        call = _q([{"name": "business_date", "grain": grain}], measures=("base_amount",))
        return format_grained_dimension_values(call, [{f"business_date_{grain}": value}])[0][f"business_date_{grain}"]

    assert one("year", "2025-01-01T00:00:00Z") == "2025"
    assert one("quarter", "2025-07-01T00:00:00Z") == "2025Q3"
    assert one("week", "2025-09-15T00:00:00Z") == "2025-09-15"
    assert one("day", "2025-09-15T00:00:00Z") == "2025-09-15"
    assert one("hour", "2025-09-15T13:00:00Z") == "2025-09-15 13:00"
    # A value that is not a timestamp passes through unchanged.
    assert one("month", "n/a") == "n/a"
    assert one("month", None) is None


def test_bare_dimensions_are_never_reformatted():
    from src.exec.query import format_grained_dimension_values

    call = _q(["business_date"], measures=("base_amount",))
    rows = [{"business_date": "2025-09-01T00:00:00Z", "base_amount": "1"}]
    assert format_grained_dimension_values(call, rows) is rows


def test_build_sql_emits_scalar_text_function():
    call = _q([{"expr": {"fn": "lower", "args": [{"field": "city"}]}}])
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert 'LOWER("city") AS "city_lower"' in sql
    assert 'GROUP BY LOWER("city")' in sql


def test_build_sql_emits_extract_and_round():
    call = _q([
        {"expr": {"fn": "extract",
                  "args": [{"literal": "month"}, {"field": "business_date"}]}, "alias": "m"},
        {"expr": {"fn": "round",
                  "args": [{"field": "amount"}, {"literal": 2}]}, "alias": "amt"},
    ])
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert 'EXTRACT(MONTH FROM "business_date") AS "m"' in sql
    assert 'ROUND("amount", 2) AS "amt"' in sql


def test_legacy_bare_dimension_sql_byte_for_byte():
    # R5 — a bare-dimension query must produce exactly the pre-Bug-5349 SQL.
    # country_code is non-date so the trend floor does not apply (limit 100).
    call = _q(["country_code"])
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert sql == (
        'SELECT "country_code", SUM("amount") AS "amount" '
        'FROM "modelx" '
        'GROUP BY "country_code" '
        'ORDER BY "country_code" ASC '
        'LIMIT 101'
    )


def test_alias_collision_is_deduped():
    # Two lower() expressions over different fields whose default aliases would
    # both be "<field>_lower" only collide when the field name matches; force a
    # collision against a bare dimension named the same as a generated alias.
    call = _q([
        "city_lower",
        {"expr": {"fn": "lower", "args": [{"field": "city"}]}},
    ])
    assert call.dimensions == ["city_lower", "city_lower_2"]


# ── trap fixes ─────────────────────────────────────────────────────────────
def test_hidden_dimension_expression_reaches_router_binding():
    """Bug-10393: retired agent name check; router decides expression visibility."""
    call = _q([{"expr": {"fn": "lower", "args": [{"field": "secret_col"}]}, "alias": "x"}])
    assert enforce_execution_scope(call, allowed_model_ids={UUID(MODEL)}) == UUID(MODEL)
    assert '"secret_col"' in build_sql("modelx", call, {"amount": "SUM"})

def test_trend_floor_applies_to_grained_date_dimension():
    # R2 — a DATE_TRUNC grained dimension must be recognised as a date trend so
    # the defaulted limit is raised to the trend floor (Bug-5351).
    call = _q([{"name": "business_date", "grain": "month"}])
    assert _has_date_dimension(call) is True
    assert effective_limit(call) == 1000






# ── plan dict (D2) ─────────────────────────────────────────────────────────
def test_plan_dict_carries_dimension_exprs_only_when_grained():
    from src.pipeline import _plan_dict
    grained = _q([{"name": "business_date", "grain": "month"}])
    plan = _plan_dict(grained)["query"]
    assert plan["dimensions"] == ["business_date_month"]
    assert plan["dimension_exprs"] == [{"name": "business_date", "grain": "month"}]

    bare = _q(["country_code"])
    assert "dimension_exprs" not in _plan_dict(bare)["query"]


# ── DR-B5349-P1-01 — explicit sort on an expression alias passes scope ──────




# ── DR-B5349-P1-02 — persisted grain survives follow-up plan replay ─────────
def test_dimension_exprs_round_trips_through_plan_replay():
    from src.pipeline import _plan_dict
    original = _q([{"name": "business_date", "grain": "month"}])
    plan = _plan_dict(original)  # what a follow-up sees as PREVIOUS QUERY PLAN

    # The planner replays the plan verbatim (including dimension_exprs).
    replayed = parse_tool_call(json.dumps(plan))
    assert replayed.dimension_refs[0].is_bare is False
    assert replayed.dimension_refs[0].base_fields == ("business_date",)
    sql = build_sql("modelx", replayed, {"amount": "SUM"})
    assert 'DATE_TRUNC(\'month\', "business_date")' in sql


def test_dimension_exprs_takes_precedence_over_dimensions_aliases():
    # If both keys are present, dimension_exprs (original objects) wins over the
    # display aliases so the grain is never silently dropped.
    body = {
        "model_id": MODEL,
        "measures": ["amount"],
        "dimensions": ["business_date_month"],  # flattened alias (display)
        "dimension_exprs": [{"name": "business_date", "grain": "month"}],
        "where": [], "having": [], "sort": [],
    }
    call = parse_tool_call(json.dumps({"query": body}))
    assert call.dimension_refs[0].is_bare is False
    sql = build_sql("modelx", call, {"amount": "SUM"})
    assert 'DATE_TRUNC(\'month\', "business_date")' in sql
