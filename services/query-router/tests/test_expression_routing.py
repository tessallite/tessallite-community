"""
Tests for expression-aware query routing.

Covers: SQL parser classification, aggregate rewrite (exact/coarser grain),
scalar wrapper preservation, GROUP BY emission, passthrough detection,
and fallback path.
"""
from __future__ import annotations

import types
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import sqlglot
from sqlglot import exp

from shared.semantic.canonical_dimensions import CanonicalDim
from src.rewrite.aggregate import AggregateRewriteUnsupported
from src.parsing.sql_parser import parse_sql_to_ir
from src.routing.aggregate_matcher import find_best_aggregate
from src.rewrite.query_rewriter import rewrite_for_aggregate
from src.ir.logical_query import BoundQuery, LogicalFilter, LogicalQuery, SelectExpression


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_agg(grain, columns, *, target_schema="public", physical_table_name="agg_table_123"):
    """Build a lightweight aggregate definition namespace."""
    return types.SimpleNamespace(
        id="agg_1",
        physical_table_name=physical_table_name,
        target_schema=target_schema,
        grain=grain,
        columns=columns,
        status="fresh",
        last_refreshed_at=datetime.now(timezone.utc),
        persona_id=None,
        built_for_version_id="v1",
        built_for_epoch=0,
    )


def _make_col(measure_name, stat_type, *, physical_col_name=None):
    """Build a lightweight aggregate column namespace."""
    return types.SimpleNamespace(
        physical_col_name=physical_col_name or f"{measure_name}__{stat_type}",
        stat_type=stat_type,
        measure=types.SimpleNamespace(name=measure_name) if measure_name else None,
    )


def _make_row_count_col():
    """Build the __row_count__count synthetic column."""
    return types.SimpleNamespace(
        physical_col_name="__row_count__count",
        stat_type="count",
        measure=None,
    )


def _bind(ir, measures, dimensions, *, filters=None):
    """Build a BoundQuery from an IR + list of (name, default_agg) tuples."""
    # A2: use a SimpleNamespace with explicit deployed_version_id so the
    # artifact-to-version gate sees a deterministic value matching the
    # built_for default in _make_agg, not a MagicMock that auto-creates
    # a non-matching object.
    _model = types.SimpleNamespace(id="model-1", slug="test_model", deployed_version_id="v1", deploy_epoch=0)
    return BoundQuery(
        logical_query=ir,
        model=_model,
        resolved_measures=[
            types.SimpleNamespace(name=n, default_agg=a, is_additive=True)
            for n, a in measures
        ],
        resolved_dimensions=[types.SimpleNamespace(name=n) for n in dimensions],
        resolved_filters=filters or [],
    )


def _assert_decimal_avg_division(sql: str, sum_column: str, count_column: str, *, rolled_up: bool) -> None:
    divisions = list(sqlglot.parse_one(sql, read="postgres").find_all(exp.Div))
    assert len(divisions) == 1
    division = divisions[0]
    assert isinstance(division.left, exp.Mul)
    numerator, multiplier = division.left.left, division.left.right
    assert isinstance(multiplier, exp.Literal) and not multiplier.is_int
    assert Decimal(multiplier.this) == Decimal("1")
    assert isinstance(division.right, exp.Nullif)
    denominator, zero = division.right.this, division.right.expression
    if rolled_up:
        assert isinstance(numerator, exp.Sum)
        assert isinstance(denominator, exp.Sum)
        numerator, denominator = numerator.this, denominator.this
    assert isinstance(numerator, exp.Column) and numerator.name == sum_column
    assert isinstance(denominator, exp.Column) and denominator.name == count_column
    assert isinstance(zero, exp.Literal) and zero.is_int and zero.this == "0"


def test_decimal_avg_guard_rejects_a_multiplier_that_changes_results():
    sql = 'SELECT "score__sum" * 1.0000000000000001 / NULLIF("score__count", 0) FROM agg_table'
    with pytest.raises(AssertionError):
        _assert_decimal_avg_division(sql, "score__sum", "score__count", rolled_up=False)


# ===========================================================================
# 1. Parser — SELECT expression classification
# ===========================================================================

class TestParserClassification:

    @pytest.mark.parametrize("expression", [
        "@ SUM(value)", "|/ SUM(value)", "||/ SUM(value)",
        "SUM(value) ^ 2", "ACOSD(SUM(value))", "GAMMA(SUM(value))",
    ])
    def test_mathematical_expressions_keep_their_governed_measure(self, expression):
        logical = parse_sql_to_ir(f"SELECT {expression} AS result FROM math_model", "math-model")
        assert logical.requested_measures == ["value"]
        assert logical.select_expressions[0].alias == "result"

    def test_count_1_classified_as_literal(self):
        ir = parse_sql_to_ir("SELECT dim1, COUNT(1) FROM t GROUP BY dim1", "m1")
        assert "__row_count" in ir.requested_measures
        assert "dim1" in ir.requested_dimensions
        literals = [e for e in ir.select_expressions if e.classification == "literal"]
        assert len(literals) == 1
        assert literals[0].agg_function == "count"
        assert literals[0].inner_literal == "1"

    def test_count_star_classified_as_literal(self):
        ir = parse_sql_to_ir("SELECT dim1, COUNT(*) FROM t GROUP BY dim1", "m1")
        assert "__row_count" in ir.requested_measures
        literals = [e for e in ir.select_expressions if e.classification == "literal"]
        assert len(literals) == 1
        assert literals[0].agg_function == "count"
        assert literals[0].inner_literal == "*"

    def test_count_numeric_literal_classified_as_literal(self):
        """COUNT(100), COUNT(42), etc. are semantically COUNT(*)."""
        for lit, expected_val in [("100", "100"), ("42", "42"), ("0", "0"), ("3.14", "3.14")]:
            ir = parse_sql_to_ir(f"SELECT dim1, COUNT({lit}) FROM t GROUP BY dim1", "m1")
            assert "__row_count" in ir.requested_measures, f"COUNT({lit}) should add __row_count"
            literals = [e for e in ir.select_expressions if e.classification == "literal"]
            assert len(literals) == 1, f"COUNT({lit}) should classify as literal"
            assert literals[0].agg_function == "count"
            assert literals[0].inner_literal == expected_val

    def test_count_string_literal_classified_as_literal(self):
        """COUNT('x'), COUNT('hello') are semantically COUNT(*)."""
        ir = parse_sql_to_ir("SELECT dim1, COUNT('x') FROM t GROUP BY dim1", "m1")
        assert "__row_count" in ir.requested_measures
        literals = [e for e in ir.select_expressions if e.classification == "literal"]
        assert len(literals) == 1
        assert literals[0].agg_function == "count"
        assert literals[0].inner_literal == "x"

    def test_count_boolean_literal_classified_as_literal(self):
        """COUNT(TRUE) is semantically COUNT(*)."""
        ir = parse_sql_to_ir("SELECT dim1, COUNT(TRUE) FROM t GROUP BY dim1", "m1")
        assert "__row_count" in ir.requested_measures
        literals = [e for e in ir.select_expressions if e.classification == "literal"]
        assert len(literals) == 1
        assert literals[0].agg_function == "count"

    def test_count_negative_literal_classified_as_literal(self):
        """COUNT(-1) is semantically COUNT(*)."""
        ir = parse_sql_to_ir("SELECT dim1, COUNT(-1) FROM t GROUP BY dim1", "m1")
        assert "__row_count" in ir.requested_measures
        literals = [e for e in ir.select_expressions if e.classification == "literal"]
        assert len(literals) == 1
        assert literals[0].agg_function == "count"

    def test_sum_column_classified_as_analytical(self):
        ir = parse_sql_to_ir("SELECT SUM(revenue) FROM t", "m1")
        assert "revenue" in ir.requested_measures
        analytics = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert len(analytics) == 1
        assert analytics[0].agg_function == "sum"
        assert analytics[0].inner_column == "revenue"

    def test_avg_column_classified_as_analytical(self):
        ir = parse_sql_to_ir("SELECT AVG(price) FROM t", "m1")
        assert "price" in ir.requested_measures
        analytics = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert len(analytics) == 1
        assert analytics[0].agg_function == "avg"
        assert analytics[0].inner_column == "price"

    def test_min_max_classified_as_analytical(self):
        ir = parse_sql_to_ir("SELECT MIN(price), MAX(price) FROM t", "m1")
        assert "price" in ir.requested_measures
        analytics = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert len(analytics) == 2
        funcs = {e.agg_function for e in analytics}
        assert funcs == {"min", "max"}

    def test_count_distinct_classified_as_analytical(self):
        ir = parse_sql_to_ir("SELECT COUNT(DISTINCT customer_id) FROM t", "m1")
        assert "customer_id" in ir.requested_measures
        analytics = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert len(analytics) == 1
        assert analytics[0].agg_function == "count_distinct"
        assert analytics[0].inner_column == "customer_id"

    def test_bare_column_classified_as_passthrough_with_inner_column(self):
        ir = parse_sql_to_ir("SELECT dim1 FROM t", "m1")
        assert "dim1" in ir.requested_dimensions
        pts = [e for e in ir.select_expressions if e.classification == "passthrough"]
        assert len(pts) == 1
        assert pts[0].inner_column == "dim1"
        assert pts[0].agg_function is None

    def test_scalar_wrapper_around_aggregate_classified_as_analytical(self):
        ir = parse_sql_to_ir(
            "SELECT ROUND(SUM(revenue), 2) AS rounded_rev FROM t", "m1"
        )
        assert "revenue" in ir.requested_measures
        analytics = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert len(analytics) == 1
        assert analytics[0].agg_function == "sum"
        assert analytics[0].inner_column == "revenue"
        assert analytics[0].alias == "rounded_rev"

    def test_complex_aggregate_expr_classified_as_passthrough(self):
        ir = parse_sql_to_ir("SELECT SUM(price * qty) AS total FROM t", "m1")
        # Bug-10460: both inputs are bound (persona allow-list, CLS, RLS) ...
        assert {"price", "qty"} <= set(ir.requested_measures)
        # ... while the expression stays a non-routable passthrough.
        pts = [e for e in ir.select_expressions if e.classification == "passthrough"]
        assert any(e.agg_function is not None for e in pts)
        assert all(e.inner_column is None and not e.composable for e in pts)

    def test_mixed_select_list(self):
        sql = "SELECT dim1, SUM(revenue), COUNT(*), AVG(price) FROM t GROUP BY dim1"
        ir = parse_sql_to_ir(sql, "m1")

        assert "dim1" in ir.requested_dimensions
        assert "revenue" in ir.requested_measures
        assert "__row_count" in ir.requested_measures
        assert "price" in ir.requested_measures

        classifications = [e.classification for e in ir.select_expressions]
        assert "passthrough" in classifications  # dim1
        assert "analytical" in classifications   # SUM(revenue), AVG(price)
        assert "literal" in classifications      # COUNT(*)

    def test_alias_preserved(self):
        ir = parse_sql_to_ir("SELECT SUM(revenue) AS total_rev FROM t", "m1")
        analytics = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert analytics[0].alias == "total_rev"

    def test_no_alias_is_none(self):
        ir = parse_sql_to_ir("SELECT SUM(revenue) FROM t", "m1")
        analytics = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert analytics[0].alias is None


# ===========================================================================
# 2. Parser — grain and dimensions
# ===========================================================================

class TestParserGrainAndDimensions:

    def test_group_by_sets_grain(self):
        ir = parse_sql_to_ir("SELECT dim1, SUM(x) FROM t GROUP BY dim1", "m1")
        assert ir.grain == ["dim1"]

    def test_multiple_group_by(self):
        ir = parse_sql_to_ir("SELECT a, b, SUM(x) FROM t GROUP BY a, b", "m1")
        assert ir.grain == ["a", "b"]

    def test_no_group_by_empty_grain(self):
        ir = parse_sql_to_ir("SELECT SUM(x) FROM t", "m1")
        assert ir.grain == []

    def test_dimensions_include_bare_selects(self):
        ir = parse_sql_to_ir("SELECT a, b FROM t", "m1")
        assert set(ir.requested_dimensions) == {"a", "b"}

    def test_order_by_extracted(self):
        ir = parse_sql_to_ir(
            "SELECT a, SUM(x) FROM t GROUP BY a ORDER BY a DESC", "m1"
        )
        assert ir.order_by == [("a", "desc")]

    def test_limit_and_offset_extracted(self):
        ir = parse_sql_to_ir("SELECT a FROM t LIMIT 10 OFFSET 5", "m1")
        assert ir.limit == 10
        assert ir.offset == 5


# ===========================================================================
# 3. Parser — filters
# ===========================================================================

class TestParserFilters:

    def test_eq_filter(self):
        ir = parse_sql_to_ir("SELECT a FROM t WHERE a = 'x'", "m1")
        assert len(ir.filters) == 1
        assert ir.filters[0].operator == "eq"
        assert ir.filters[0].value == "x"

    def test_in_filter(self):
        ir = parse_sql_to_ir("SELECT a FROM t WHERE a IN ('x', 'y')", "m1")
        assert len(ir.filters) == 1
        assert ir.filters[0].operator == "in"
        assert ir.filters[0].value == ["x", "y"]

    def test_between_filter(self):
        ir = parse_sql_to_ir("SELECT a FROM t WHERE a BETWEEN 1 AND 10", "m1")
        assert len(ir.filters) == 1
        assert ir.filters[0].operator == "between"
        assert ir.filters[0].value == (1, 10)

    def test_is_null_filter(self):
        ir = parse_sql_to_ir("SELECT a FROM t WHERE a IS NULL", "m1")
        assert any(f.operator == "is_null" for f in ir.filters)


# ===========================================================================
# 4. Rewriter — aggregate path, exact grain
# ===========================================================================

class TestRewriterExactGrain:

    def test_count_1_exact_grain_no_re_agg(self):
        """COUNT(1) at exact grain -> direct column reference, no SUM()."""
        ir = parse_sql_to_ir(
            "SELECT dim1, COUNT(1) AS my_count FROM t GROUP BY dim1", "m1"
        )
        agg = _make_agg(
            ["dim1"], [_make_col("revenue", "sum"), _make_row_count_col()]
        )
        bq = _bind(ir, [("__row_count", "count")], ["dim1"])
        sql = rewrite_for_aggregate(bq, agg)

        assert '"__row_count__count"' in sql
        assert "SUM(" not in sql

    def test_count_star_exact_grain_no_re_agg(self):
        """COUNT(*) at exact grain -> direct column reference."""
        ir = parse_sql_to_ir(
            "SELECT dim1, COUNT(*) AS cnt FROM t GROUP BY dim1", "m1"
        )
        agg = _make_agg(["dim1"], [_make_row_count_col()])
        bq = _bind(ir, [("__row_count", "count")], ["dim1"])
        sql = rewrite_for_aggregate(bq, agg)

        assert '"__row_count__count"' in sql
        assert "SUM(" not in sql

    @pytest.mark.parametrize("lit", ["100", "'x'", "TRUE", "-1"])
    def test_count_arbitrary_literal_exact_grain(self, lit):
        """COUNT(<any literal>) at exact grain -> __row_count__count column."""
        ir = parse_sql_to_ir(
            f"SELECT dim1, COUNT({lit}) FROM t GROUP BY dim1", "m1"
        )
        agg = _make_agg(["dim1"], [_make_row_count_col()])
        bq = _bind(ir, [("__row_count", "count")], ["dim1"])
        sql = rewrite_for_aggregate(bq, agg)

        assert '"__row_count__count"' in sql, f"COUNT({lit}) should rewrite to __row_count__count"
        assert "SUM(" not in sql

    @pytest.mark.parametrize("lit", ["100", "'x'", "TRUE", "-1"])
    def test_count_arbitrary_literal_coarser_grain(self, lit):
        """COUNT(<any literal>) at coarser grain -> SUM(__row_count__count)."""
        ir = parse_sql_to_ir(f"SELECT COUNT({lit}) AS total FROM t", "m1")
        agg = _make_agg(["dim1"], [_make_row_count_col()])
        bq = _bind(ir, [("__row_count", "count")], [])
        sql = rewrite_for_aggregate(bq, agg)

        assert 'SUM("__row_count__count")' in sql, f"COUNT({lit}) coarser grain should SUM"

    def test_sum_exact_grain_direct_column(self):
        """SUM(revenue) at exact grain -> direct column reference."""
        ir = parse_sql_to_ir(
            "SELECT dim1, SUM(revenue) AS rev FROM t GROUP BY dim1", "m1"
        )
        agg = _make_agg(
            ["dim1"], [_make_col("revenue", "sum"), _make_row_count_col()]
        )
        bq = _bind(ir, [("revenue", "sum")], ["dim1"])
        sql = rewrite_for_aggregate(bq, agg)

        assert '"revenue__sum"' in sql
        assert "SUM(" not in sql

    def test_avg_exact_grain_derived_from_sum_count(self):
        """AVG(revenue) at exact grain -> sum/count derivation."""
        ir = parse_sql_to_ir(
            "SELECT dim1, AVG(revenue) AS avg_rev FROM t GROUP BY dim1", "m1"
        )
        agg = _make_agg(
            ["dim1"],
            [
                _make_col("revenue", "sum"),
                _make_col("revenue", "count"),
                _make_row_count_col(),
            ],
        )
        bq = _bind(ir, [("revenue", "avg")], ["dim1"])
        sql = rewrite_for_aggregate(bq, agg)

        assert '"revenue__sum"' in sql
        assert '"revenue__count"' in sql
        assert "NULLIF" in sql

    def test_min_exact_grain_direct_column(self):
        """MIN at exact grain -> direct column reference."""
        ir = parse_sql_to_ir("SELECT MIN(price) FROM t", "m1")
        agg = _make_agg(
            [], [_make_col("price", "min"), _make_row_count_col()]
        )
        bq = _bind(ir, [("price", "min")], [])
        sql = rewrite_for_aggregate(bq, agg)

        assert '"price__min"' in sql


# ===========================================================================
# 5. Rewriter — aggregate path, coarser grain (re-aggregation)
# ===========================================================================

class TestRewriterCoarserGrain:

    def test_count_star_coarser_grain_sums_row_count(self):
        """COUNT(*) with no dims against aggregate with dim1 -> SUM(__row_count__count)."""
        ir = parse_sql_to_ir("SELECT COUNT(*) AS total FROM t", "m1")
        agg = _make_agg(["dim1"], [_make_row_count_col()])
        bq = _bind(ir, [("__row_count", "count")], [])
        sql = rewrite_for_aggregate(bq, agg)

        assert 'SUM("__row_count__count")' in sql

    def test_sum_coarser_grain_re_sums(self):
        """SUM(revenue) at coarser grain -> SUM(revenue__sum)."""
        ir = parse_sql_to_ir(
            "SELECT dim1, SUM(revenue) AS rev FROM t GROUP BY dim1", "m1"
        )
        agg = _make_agg(
            ["dim1", "dim2"],
            [_make_col("revenue", "sum"), _make_row_count_col()],
        )
        bq = _bind(ir, [("revenue", "sum")], ["dim1"])
        sql = rewrite_for_aggregate(bq, agg)

        assert 'SUM("revenue__sum")' in sql

    def test_coarser_grain_includes_group_by(self):
        """Re-aggregation queries must include GROUP BY for dimensions."""
        ir = parse_sql_to_ir(
            "SELECT dim1, SUM(revenue) FROM t GROUP BY dim1", "m1"
        )
        agg = _make_agg(
            ["dim1", "dim2"],
            [_make_col("revenue", "sum"), _make_row_count_col()],
        )
        bq = _bind(ir, [("revenue", "sum")], ["dim1"])
        sql = rewrite_for_aggregate(bq, agg)

        assert "GROUP BY" in sql
        assert '"dim1"' in sql

    def test_exact_grain_no_group_by(self):
        """Exact grain queries should NOT add GROUP BY (no re-aggregation)."""
        ir = parse_sql_to_ir(
            "SELECT dim1, SUM(revenue) FROM t GROUP BY dim1", "m1"
        )
        agg = _make_agg(
            ["dim1"], [_make_col("revenue", "sum"), _make_row_count_col()]
        )
        bq = _bind(ir, [("revenue", "sum")], ["dim1"])
        sql = rewrite_for_aggregate(bq, agg)

        assert "GROUP BY" not in sql

    def test_min_coarser_grain_re_aggregates_with_min(self):
        """MIN at coarser grain -> MIN(price__min), not SUM."""
        ir = parse_sql_to_ir("SELECT MIN(price) FROM t", "m1")
        agg = _make_agg(
            ["dim1"], [_make_col("price", "min"), _make_row_count_col()]
        )
        bq = _bind(ir, [("price", "min")], [])
        sql = rewrite_for_aggregate(bq, agg)

        assert 'MIN("price__min")' in sql

    def test_max_coarser_grain_re_aggregates_with_max(self):
        """MAX at coarser grain -> MAX(price__max)."""
        ir = parse_sql_to_ir("SELECT MAX(price) FROM t", "m1")
        agg = _make_agg(
            ["dim1"], [_make_col("price", "max"), _make_row_count_col()]
        )
        bq = _bind(ir, [("price", "max")], [])
        sql = rewrite_for_aggregate(bq, agg)

        assert 'MAX("price__max")' in sql

    def test_avg_coarser_grain_derived_from_sum_count(self):
        """AVG at coarser grain -> SUM(sum_col) / NULLIF(SUM(count_col), 0)."""
        ir = parse_sql_to_ir("SELECT AVG(revenue) FROM t", "m1")
        agg = _make_agg(
            ["dim1"],
            [
                _make_col("revenue", "sum"),
                _make_col("revenue", "count"),
                _make_row_count_col(),
            ],
        )
        bq = _bind(ir, [("revenue", "avg")], [])
        sql = rewrite_for_aggregate(bq, agg)

        assert 'SUM("revenue__sum")' in sql
        assert 'SUM("revenue__count")' in sql
        assert "NULLIF" in sql

    def test_grand_total_no_group_by(self):
        """Grand total (no dimensions) should NOT have GROUP BY."""
        ir = parse_sql_to_ir("SELECT COUNT(*) AS total FROM t", "m1")
        agg = _make_agg(["dim1"], [_make_row_count_col()])
        bq = _bind(ir, [("__row_count", "count")], [])
        sql = rewrite_for_aggregate(bq, agg)

        assert "GROUP BY" not in sql


# ===========================================================================
# 5b. Rewriter — stored avg column correctness (F-004-01 / F-004-05)
# ===========================================================================

def _avg_default_cols(name):
    """The physical column set an avg-default measure materialises:
    primary avg + multi-stat sum/count/min/max (MULTI_STAT_MAP['avg'])."""
    return [
        _make_col(name, "avg"),
        _make_col(name, "sum"),
        _make_col(name, "count"),
        _make_col(name, "min"),
        _make_col(name, "max"),
        _make_row_count_col(),
    ]


class TestAvgStoredColumnCorrectness:
    """F-004-01: a stored avg column must NEVER be re-aggregated at coarser
    grain — SUM of stored averages is not an average. The coarser-grain
    answer is always the count-weighted SUM(sum)/SUM(count) decomposition;
    the stored avg column is readable at exact grain only."""

    def test_avg_coarser_grain_with_stored_avg_col_decomposes(self):
        """The critical mode from the report: avg-default measure, aggregate
        holds score__avg AND sum/count, query at coarser grain. Must emit the
        decomposition, never SUM(score__avg)."""
        ir = parse_sql_to_ir("SELECT AVG(score) FROM t", "m1")
        agg = _make_agg(["country", "region"], _avg_default_cols("score"))
        bq = _bind(ir, [("score", "avg")], [])
        sql = rewrite_for_aggregate(bq, agg)

        assert 'SUM("score__avg")' not in sql
        assert '"score__avg"' not in sql
        assert 'SUM("score__sum")' in sql
        assert 'SUM("score__count")' in sql
        assert "NULLIF" in sql

    def test_avg_exact_grain_uses_total_over_count_not_the_stored_avg(self):
        """Bug-10329: at exact grain too, total ÷ count (the source's arithmetic);
        the stored avg column is floating point and could differ in the last digits."""
        ir = parse_sql_to_ir(
            "SELECT country, AVG(score) AS s FROM t GROUP BY country", "m1"
        )
        agg = _make_agg(["country"], _avg_default_cols("score"))
        bq = _bind(ir, [("score", "avg")], ["country"])
        sql = rewrite_for_aggregate(bq, agg)

        assert '"score__avg"' not in sql
        _assert_decimal_avg_division(sql, "score__sum", "score__count", rolled_up=False)

    def test_avg_exact_grain_legacy_avg_only_aggregate_reads_the_stored_avg(self):
        ir = parse_sql_to_ir(
            "SELECT country, AVG(score) AS s FROM t GROUP BY country", "m1"
        )
        agg = _make_agg(["country"], [_make_col("score", "avg"), _make_row_count_col()])
        bq = _bind(ir, [("score", "avg")], ["country"])
        assert '"score__avg"' in rewrite_for_aggregate(bq, agg)

    def test_avg_coarser_grain_avg_only_aggregate_never_sums_averages(self):
        """Defence-in-depth: a legacy avg-only aggregate (no sum/count) at
        coarser grain declines to the source, never a re-aggregation of the
        stored averages. (The matcher gates this shape to exact grain, so the
        rewriter should not normally see it.)"""
        ir = parse_sql_to_ir("SELECT AVG(score) FROM t", "m1")
        agg = _make_agg(
            ["country"], [_make_col("score", "avg"), _make_row_count_col()]
        )
        bq = _bind(ir, [("score", "avg")], [])
        with pytest.raises(AggregateRewriteUnsupported, match="'avg'"):
            rewrite_for_aggregate(bq, agg)

    def test_avg_decomposition_avoids_integer_division(self):
        """F-004-05: decimal promotion prevents integer division at both grains."""
        ir = parse_sql_to_ir("SELECT AVG(days) FROM t", "m1")
        agg = _make_agg(
            ["d"],
            [
                _make_col("days", "sum"),
                _make_col("days", "count"),
                _make_row_count_col(),
            ],
        )
        bq = _bind(ir, [("days", "avg")], [])
        sql = rewrite_for_aggregate(bq, agg)
        _assert_decimal_avg_division(sql, "days__sum", "days__count", rolled_up=True)

        ir2 = parse_sql_to_ir("SELECT d, AVG(days) FROM t GROUP BY d", "m1")
        agg2 = _make_agg(
            ["d"],
            [
                _make_col("days", "sum"),
                _make_col("days", "count"),
                _make_row_count_col(),
            ],
        )
        bq2 = _bind(ir2, [("days", "avg")], ["d"])
        sql2 = rewrite_for_aggregate(bq2, agg2)
        _assert_decimal_avg_division(sql2, "days__sum", "days__count", rolled_up=False)

    def test_having_avg_decomposition_avoids_integer_division(self):
        """The HAVING avg mapper keeps decimal promotion and a guarded divisor."""
        ir = parse_sql_to_ir(
            "SELECT d, SUM(days) FROM t GROUP BY d HAVING AVG(days) > 3",
            "m1",
        )
        agg = _make_agg(
            ["d", "e"],
            [
                _make_col("days", "sum"),
                _make_col("days", "count"),
                _make_row_count_col(),
            ],
        )
        bq = _bind(ir, [("days", "sum")], ["d"])
        sql = rewrite_for_aggregate(bq, agg)
        assert "HAVING" in sql.upper()
        _assert_decimal_avg_division(sql, "days__sum", "days__count", rolled_up=True)


# ===========================================================================
# 6. Rewriter — scalar wrapper preservation
# ===========================================================================

class TestRewriterScalarWrappers:

    @pytest.mark.parametrize("wrapper,target,refusal", [
        ("ROUND", "postgres", None),
        ("TRUNC", "postgres", None),
        ("TRUNC", "spark", r"spark.*PostgreSQL trunc\(\)"),
    ])
    def test_aggregate_scalar_wrapper_is_preserved_or_refused(self, wrapper, target, refusal):
        from src.rewrite.aggregate import AggregateRewriteUnsupported

        ir = parse_sql_to_ir(f"SELECT {wrapper}(SUM(revenue), 2) AS value FROM t", "m1")
        agg = _make_agg(
            [], [_make_col("revenue", "sum"), _make_row_count_col()]
        )
        bq = _bind(ir, [("revenue", "sum")], [])
        if refusal:
            with pytest.raises(AggregateRewriteUnsupported, match=refusal):
                rewrite_for_aggregate(bq, agg, target)
        else:
            sql = rewrite_for_aggregate(bq, agg, target)
            projection = sqlglot.parse_one(sql, read=target).selects[0].this
            assert projection.sql_name() == wrapper
            assert projection.this.name == "revenue__sum"
            assert projection.args["decimals"].to_py() == 2

    @pytest.mark.parametrize("expression,measure,stat,grain,target", [
        ("COUNT(*)", "__row_count", "count", [], "bigquery"),
        ("COUNT(*)", "__row_count", "count", ["country"], "tsql"),
        ("SUM(revenue)", "revenue", "sum", ["country"], "redshift"),
        ("COUNT(DISTINCT user_id)", "user_id", "count_distinct", [], "postgres"),
    ])
    def test_stored_totals_cannot_answer_row_filtered_aggregates(
        self, expression, measure, stat, grain, target,
    ):
        from src.rewrite.aggregate import AggregateRewriteUnsupported

        ir = parse_sql_to_ir(f"SELECT {expression} FILTER (WHERE revenue > 0) FROM t", "m1")
        columns = [_make_row_count_col()]
        if measure != "__row_count":
            columns.append(_make_col(measure, stat))
        bq = _bind(ir, [(measure, stat)], [])

        with pytest.raises(AggregateRewriteUnsupported, match=rf"{target}.*Aggregate FILTER.*source rows"):
            rewrite_for_aggregate(bq, _make_agg(grain, columns), target)


# ===========================================================================
# 6b. Rewriter — COUNT(DISTINCT) exact grain (F-004-02)
# ===========================================================================

class TestRewriterCountDistinct:

    def test_count_distinct_exact_grain_reads_stored_column(self):
        """F-004-02: COUNT(DISTINCT user_id) at exact grain reads the stored
        ``user_id__count_distinct`` column, NOT the raw ``COUNT(DISTINCT
        user_id)`` against a table that has no ``user_id`` column."""
        ir = parse_sql_to_ir(
            "SELECT country, COUNT(DISTINCT user_id) AS uu "
            "FROM t GROUP BY country",
            "m1",
        )
        agg = _make_agg(
            ["country"],
            [
                _make_col("user_id", "count_distinct"),
                _make_row_count_col(),
            ],
        )
        bq = _bind(ir, [("user_id", "count_distinct")], ["country"])
        sql = rewrite_for_aggregate(bq, agg)

        assert '"user_id__count_distinct"' in sql
        assert "NULL" not in sql.upper()
        # The raw COUNT(DISTINCT ...) function call must NOT survive — the bare
        # ``user_id`` column does not exist in the aggregate table. The stored
        # column name (count_distinct suffix) is fine; a COUNT( function call
        # is not.
        assert "COUNT(" not in sql.upper()


# ===========================================================================
# 6c. Rewriter — HAVING stat coverage / DISTINCT (F-004-04)
# ===========================================================================

class TestRewriterHaving:

    def test_having_count_distinct_uses_count_distinct_column(self):
        """F-004-04: HAVING COUNT(DISTINCT c) reads the stored
        ``c__count_distinct`` column, NOT the row-count column (which counts
        rows, not distinct values)."""
        ir = parse_sql_to_ir(
            "SELECT country, SUM(revenue) FROM t GROUP BY country "
            "HAVING COUNT(DISTINCT customer) > 10",
            "m1",
        )
        agg = _make_agg(
            ["country"],
            [
                _make_col("revenue", "sum"),
                _make_col("customer", "count_distinct"),
                _make_row_count_col(),
            ],
        )
        bq = _bind(ir, [("revenue", "sum")], ["country"])
        sql = rewrite_for_aggregate(bq, agg)

        assert '"customer__count_distinct"' in sql
        # Must NOT substitute the row-count column for the distinct count.
        assert '"__row_count__count" > 10' not in sql
        assert 'SUM("__row_count__count") > 10' not in sql

    def test_having_missing_stat_fails_loud(self):
        """F-004-04: HAVING MAX(x) against an aggregate that stores only
        x__sum must NOT silently substitute the sum column — the rewriter
        raises so the router falls back to source."""
        from src.rewrite.query_rewriter import AggregateRewriteUnsupported

        ir = parse_sql_to_ir(
            "SELECT country, SUM(x) FROM t GROUP BY country HAVING MAX(x) > 5",
            "m1",
        )
        agg = _make_agg(
            ["country"],
            [_make_col("x", "sum"), _make_row_count_col()],
        )
        bq = _bind(ir, [("x", "sum")], ["country"])
        with pytest.raises(AggregateRewriteUnsupported):
            rewrite_for_aggregate(bq, agg)


# ===========================================================================
# 7. Rewriter — WHERE / ORDER BY / LIMIT / OFFSET
# ===========================================================================

class TestRewriterClauses:

    def test_where_rendered(self):
        ir = parse_sql_to_ir(
            "SELECT dim1, SUM(revenue) FROM t WHERE dim1 = 'US' GROUP BY dim1",
            "m1",
        )
        agg = _make_agg(
            ["dim1"], [_make_col("revenue", "sum"), _make_row_count_col()]
        )
        bq = _bind(
            ir,
            [("revenue", "sum")],
            ["dim1"],
            filters=[LogicalFilter("dim1", "eq", "US")],
        )
        sql = rewrite_for_aggregate(bq, agg)

        assert "WHERE" in sql
        assert "'US'" in sql

    def test_limit_rendered(self):
        ir = parse_sql_to_ir("SELECT dim1 FROM t LIMIT 50", "m1")
        agg = _make_agg(["dim1"], [_make_row_count_col()])
        bq = _bind(ir, [], ["dim1"])
        sql = rewrite_for_aggregate(bq, agg)

        assert "LIMIT 50" in sql

    def test_order_by_rendered(self):
        ir = parse_sql_to_ir(
            "SELECT dim1, SUM(revenue) FROM t GROUP BY dim1 ORDER BY dim1 DESC",
            "m1",
        )
        agg = _make_agg(
            ["dim1"], [_make_col("revenue", "sum"), _make_row_count_col()]
        )
        bq = _bind(ir, [("revenue", "sum")], ["dim1"])
        sql = rewrite_for_aggregate(bq, agg)

        assert "ORDER BY" in sql
        assert "DESC" in sql


# ===========================================================================
# 8. Rewriter — table reference
# ===========================================================================

class TestRewriterTableRef:

    def test_schema_qualified_table(self):
        ir = parse_sql_to_ir("SELECT dim1 FROM t", "m1")
        agg = _make_agg(
            ["dim1"], [_make_row_count_col()], target_schema="trgt"
        )
        bq = _bind(ir, [], ["dim1"])
        sql = rewrite_for_aggregate(bq, agg)

        assert '"trgt"."agg_table_123"' in sql

    def test_no_schema_just_table(self):
        ir = parse_sql_to_ir("SELECT dim1 FROM t", "m1")
        agg = _make_agg(
            ["dim1"], [_make_row_count_col()], target_schema=""
        )
        bq = _bind(ir, [], ["dim1"])
        sql = rewrite_for_aggregate(bq, agg)

        assert '"agg_table_123"' in sql
        assert '""."agg_table_123"' not in sql


# ===========================================================================
# 9. Passthrough detection
# ===========================================================================

class TestPassthroughDetection:

    def test_bare_dimensions_do_not_set_passthrough(self):
        """Bare dimension columns should NOT trigger has_passthrough_expressions."""
        ir = parse_sql_to_ir(
            "SELECT dim1, SUM(revenue) FROM t GROUP BY dim1", "m1"
        )
        has_passthrough = any(
            expr.classification == "passthrough" and expr.inner_column is None
            for expr in ir.select_expressions
        )
        assert has_passthrough is False

    def test_complex_aggregate_sets_passthrough(self):
        """SUM(price * qty) should trigger has_passthrough_expressions."""
        ir = parse_sql_to_ir("SELECT SUM(price * qty) FROM t", "m1")
        has_passthrough = any(
            expr.classification == "passthrough" and expr.inner_column is None
            for expr in ir.select_expressions
        )
        assert has_passthrough is True

    def test_stddev_classified_as_analytical_exact_grain(self):
        """Phase E: STDDEV_POP is now a routable analytical expression whose
        agg_function is the canonical stat type (exact-grain materialised col),
        not a passthrough. The sqlglot key 'stddevpop' normalises to
        'stddev_pop'."""
        ir = parse_sql_to_ir("SELECT STDDEV_POP(revenue) FROM t", "m1")
        analytics = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert len(analytics) == 1
        assert analytics[0].agg_function == "stddev_pop"
        assert analytics[0].inner_column == "revenue"
        assert "revenue" in ir.requested_measures


# ===========================================================================
# 10. Fallback path (no select_expressions)
# ===========================================================================

class TestRewriterFallback:

    def test_fallback_when_no_select_expressions(self):
        """V1 queries without select_expressions should still produce valid SQL."""
        lq = LogicalQuery(
            model_id="m1",
            protocol="jdbc",
            raw_query="SELECT 1",
            requested_measures=["revenue"],
            requested_dimensions=["dim1"],
            filters=[],
            grain=["dim1"],
            order_by=[],
            limit=None,
            offset=None,
            query_fingerprint="test",
            select_expressions=[],
        )
        bq = BoundQuery(
            logical_query=lq,
            model=MagicMock(),
            resolved_measures=[
                types.SimpleNamespace(name="revenue", default_agg="sum")
            ],
            resolved_dimensions=[types.SimpleNamespace(name="dim1")],
            resolved_filters=[],
        )
        agg = _make_agg(
            ["dim1"], [_make_col("revenue", "sum"), _make_row_count_col()]
        )
        sql = rewrite_for_aggregate(bq, agg)

        assert '"dim1"' in sql
        assert '"revenue__sum"' in sql


# ===========================================================================
# 11. Fingerprint
# ===========================================================================

class TestFingerprint:

    def test_same_query_same_fingerprint(self):
        ir1 = parse_sql_to_ir("SELECT SUM(x) FROM t GROUP BY a", "m1")
        ir2 = parse_sql_to_ir("SELECT SUM(x) FROM t GROUP BY a", "m1")
        assert ir1.query_fingerprint == ir2.query_fingerprint

    def test_different_measures_different_fingerprint(self):
        ir1 = parse_sql_to_ir("SELECT SUM(x) FROM t GROUP BY a", "m1")
        ir2 = parse_sql_to_ir("SELECT SUM(y) FROM t GROUP BY a", "m1")
        assert ir1.query_fingerprint != ir2.query_fingerprint


# ===========================================================================
# 12. Registry integration
# ===========================================================================

class TestRegistryIntegration:

    def test_known_aggregate_funcs(self):
        from src.registry import get_aggregate_func
        assert get_aggregate_func("count") is not None
        assert get_aggregate_func("sum") is not None
        assert get_aggregate_func("avg") is not None
        assert get_aggregate_func("min") is not None
        assert get_aggregate_func("max") is not None
        assert get_aggregate_func("count_distinct") is not None

    def test_unknown_func_returns_none(self):
        from src.registry import get_aggregate_func
        assert get_aggregate_func("nonexistent_func") is None

    def test_scalar_transparent(self):
        from src.registry import get_scalar_func
        assert get_scalar_func("round") == "transparent"
        assert get_scalar_func("coalesce") == "transparent"
        assert get_scalar_func("cast") == "transparent"

    def test_pseudo_literals(self):
        from src.registry import is_pseudo_literal
        assert is_pseudo_literal("1") == "row_marker"
        assert is_pseudo_literal("*") == "row_marker"
        assert is_pseudo_literal("42") == "row_marker"
        assert is_pseudo_literal("foo") == "constant"

    def test_routing_types(self):
        from src.registry import get_aggregate_func
        assert get_aggregate_func("sum")["routing"] == "mappable"
        assert get_aggregate_func("avg")["routing"] == "derivable"
        # MIN/MAX are re-aggregatable (MIN(MIN)=MIN, MAX(MAX)=MAX) — mappable,
        # not exact_grain (Q8 exact-grain was only for COUNT DISTINCT / median).
        assert get_aggregate_func("min")["routing"] == "mappable"
        assert get_aggregate_func("max")["routing"] == "mappable"
        assert get_aggregate_func("count_distinct")["routing"] == "exact_grain"
        # Phase E: STDDEV/VAR are materialisable (opt-in include_stats) and
        # routable at exact grain — no longer passthrough.
        assert get_aggregate_func("stddev_pop")["routing"] == "exact_grain"
        assert get_aggregate_func("stddev_samp")["routing"] == "exact_grain"
        assert get_aggregate_func("var_pop")["routing"] == "exact_grain"
        assert get_aggregate_func("var_samp")["routing"] == "exact_grain"


# ===========================================================================
# Cause A — Paren normalization (routing classification must be invariant
# under semantically-transparent grouping; `(SUM(x))` == `SUM(x)`).
# ===========================================================================

class TestParenNormalization:

    def test_parenthesized_sum_classified_as_analytical(self):
        ir = parse_sql_to_ir("SELECT (SUM(revenue)) AS value FROM t", "m1")
        assert "revenue" in ir.requested_measures
        analytics = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert len(analytics) == 1
        assert analytics[0].agg_function == "sum"
        assert analytics[0].inner_column == "revenue"
        assert not any(e.classification == "passthrough" for e in ir.select_expressions)

    def test_nested_parens_classified_as_analytical(self):
        ir = parse_sql_to_ir("SELECT ((SUM(revenue))) FROM t", "m1")
        analytics = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert len(analytics) == 1
        assert analytics[0].agg_function == "sum"
        assert analytics[0].inner_column == "revenue"
        assert not any(e.classification == "passthrough" for e in ir.select_expressions)

    def test_classification_invariant_to_redundant_parens(self):
        bare = parse_sql_to_ir("SELECT SUM(revenue) FROM t", "m1")
        paren = parse_sql_to_ir("SELECT (SUM(revenue)) FROM t", "m1")
        bare_cls = [e.classification for e in bare.select_expressions]
        paren_cls = [e.classification for e in paren.select_expressions]
        assert bare_cls == paren_cls == ["analytical"]
        assert sorted(bare.requested_measures) == sorted(paren.requested_measures)

    def test_parenthesized_min_classified_as_analytical(self):
        ir = parse_sql_to_ir("SELECT (MIN(price)) FROM t", "m1")
        analytics = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert len(analytics) == 1
        assert analytics[0].agg_function == "min"
        assert analytics[0].inner_column == "price"

    def test_parenthesized_sum_rewrites_like_bare(self):
        ir = parse_sql_to_ir("SELECT (SUM(revenue)) FROM t", "m1")
        agg = _make_agg(["dim1"], [_make_col("revenue", "sum"), _make_row_count_col()])
        bq = _bind(ir, [("revenue", "sum")], [])
        sql = rewrite_for_aggregate(bq, agg)
        assert 'SUM("revenue__sum")' in sql


# ===========================================================================
# Cause B — Composed-aggregate routing (scalar compositions of re-aggregatable
# aggregates: ratios, CASE). Each aggregate node maps to its OWN column.
# ===========================================================================

class TestComposedAggregateRouting:

    def test_ratio_two_sums_marked_composable(self):
        # Composable stays classification="passthrough" (source path unchanged)
        # but carries composable=True so the matcher does not bail.
        ir = parse_sql_to_ir('SELECT SUM(kyc)/SUM(login) AS v FROM t', "m1")
        assert "kyc" in ir.requested_measures
        assert "login" in ir.requested_measures
        comp = [e for e in ir.select_expressions if e.composable]
        assert len(comp) == 1
        assert sorted(comp[0].agg_functions) == ["sum", "sum"]

    def test_case_ratio_marked_composable(self):
        ir = parse_sql_to_ir(
            'SELECT CASE WHEN SUM(login)=0 THEN NULL ELSE SUM(kyc)*1.0/SUM(login) END AS v FROM t', "m1")
        comp = [e for e in ir.select_expressions if e.composable]
        assert len(comp) == 1

    def test_sum_of_product_not_composable(self):
        ir = parse_sql_to_ir('SELECT SUM(qty * price) AS v FROM t', "m1")
        assert not any(e.composable for e in ir.select_expressions)

    def test_stddev_in_ratio_not_composable(self):
        ir = parse_sql_to_ir('SELECT SUM(a)/STDDEV(b) AS v FROM t', "m1")
        assert not any(e.composable for e in ir.select_expressions)

    def test_bare_column_in_expression_not_composable(self):
        ir = parse_sql_to_ir('SELECT SUM(a) + b AS v FROM t', "m1")
        assert not any(e.composable for e in ir.select_expressions)

    def test_ratio_rewrites_each_sum_to_own_column(self):
        ir = parse_sql_to_ir('SELECT SUM(kyc)/SUM(login) AS v FROM t', "m1")
        agg = _make_agg(["dim1"], [_make_col("kyc", "sum"), _make_col("login", "sum"), _make_row_count_col()])
        bq = _bind(ir, [("kyc", "sum"), ("login", "sum")], [])
        sql = rewrite_for_aggregate(bq, agg)
        assert 'SUM("kyc__sum")' in sql
        assert 'SUM("login__sum")' in sql

    def test_case_ratio_preserves_case_and_maps_both(self):
        ir = parse_sql_to_ir(
            'SELECT CASE WHEN SUM(login)=0 THEN NULL ELSE SUM(kyc)*1.0/SUM(login) END AS v FROM t', "m1")
        agg = _make_agg(["dim1"], [_make_col("kyc", "sum"), _make_col("login", "sum"), _make_row_count_col()])
        bq = _bind(ir, [("kyc", "sum"), ("login", "sum")], [])
        sql = rewrite_for_aggregate(bq, agg)
        assert 'SUM("kyc__sum")' in sql
        assert 'SUM("login__sum")' in sql
        assert "CASE" in sql.upper()

    def test_sum_over_count_ratio_maps_both(self):
        ir = parse_sql_to_ir('SELECT SUM(amount)/COUNT(*) AS v FROM t', "m1")
        agg = _make_agg(["dim1"], [_make_col("amount", "sum"), _make_row_count_col()])
        bq = _bind(ir, [("amount", "sum"), ("__row_count", "count")], [])
        sql = rewrite_for_aggregate(bq, agg)
        assert 'SUM("amount__sum")' in sql
        assert 'SUM("__row_count__count")' in sql

    def test_avg_ratio_derives_each_avg_from_sum_count(self):
        ir = parse_sql_to_ir('SELECT AVG(a)/AVG(b) AS v FROM t', "m1")
        agg = _make_agg(["dim1"], [
            _make_col("a", "sum"), _make_col("a", "count"),
            _make_col("b", "sum"), _make_col("b", "count"),
            _make_row_count_col(),
        ])
        bq = _bind(ir, [("a", "avg"), ("b", "avg")], [])
        sql = rewrite_for_aggregate(bq, agg)
        assert 'SUM("a__sum")' in sql and 'NULLIF(SUM("a__count")' in sql
        assert 'SUM("b__sum")' in sql and 'NULLIF(SUM("b__count")' in sql

    def test_composable_carries_inner_aggregate_column_pairs(self):
        # HIGH-1: the parser must record each composable node's (column, func)
        # pair so the matcher can require the exact stat column, not just the
        # function name.
        ir = parse_sql_to_ir('SELECT MAX(a)/MAX(b) AS v FROM t', "m1")
        comp = [e for e in ir.select_expressions if e.composable]
        assert len(comp) == 1
        assert sorted(comp[0].inner_aggregates) == [("a", "max"), ("b", "max")]

    def test_composable_count_star_pair_uses_row_count(self):
        ir = parse_sql_to_ir('SELECT SUM(a)/COUNT(*) AS v FROM t', "m1")
        comp = [e for e in ir.select_expressions if e.composable]
        assert len(comp) == 1
        assert sorted(comp[0].inner_aggregates) == [("__row_count", "count"), ("a", "sum")]

    def test_count_only_composite_rewrites_each_node_to_row_count(self):
        # MEDIUM-1: a pure count-only composite (COUNT(*)/COUNT(*)) must rewrite
        # each node to the aggregate row-count column so the result is exact:
        # SUM("__row_count__count") / SUM("__row_count__count").
        ir = parse_sql_to_ir('SELECT COUNT(*)/COUNT(*) AS v FROM t', "m1")
        agg = _make_agg(["dim1"], [_make_col("a", "sum"), _make_row_count_col()])
        bq = _bind(ir, [], [])
        sql = rewrite_for_aggregate(bq, agg)
        assert sql.upper().count('SUM("__ROW_COUNT__COUNT")') == 2

    def test_composable_node_declines_when_exact_stat_column_absent(self):
        # Defence-in-depth: the rewriter must NOT substitute a different stat
        # for an explicit composable node. With only sum columns, MAX(a) has no
        # a__max column -> the source answers, never MAX(a__sum).
        ir = parse_sql_to_ir('SELECT MAX(a)/MAX(b) AS v FROM t', "m1")
        agg = _make_agg(["dim1"], [_make_col("a", "sum"), _make_col("b", "sum"), _make_row_count_col()])
        bq = _bind(ir, [("a", "sum"), ("b", "sum")], [])
        with pytest.raises(AggregateRewriteUnsupported, match="'max'"):
            rewrite_for_aggregate(bq, agg)


# ===========================================================================
# Phase D — median / percentile recognised as a materialised quantile column
# (pNN). Routed exact-grain only; non-canonical fractions stay passthrough.
# ===========================================================================

class TestPercentileParsing:

    def test_median_classified_as_p50(self):
        ir = parse_sql_to_ir("SELECT MEDIAN(amount) AS m FROM t", "m1")
        a = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert len(a) == 1
        assert a[0].agg_function == "p50"
        assert a[0].inner_column == "amount"
        assert "amount" in ir.requested_measures

    def test_percentile_cont_within_group_is_routable(self):
        # Bug-6969/5891: the ONE safe ordered-set shape
        # (PERCENTILE_CONT(literal) WITHIN GROUP (ORDER BY single-column)) is now
        # RECOGNISED and routable — NOT flagged complex (the historical F-003-07
        # dead-code trap is closed because one shared recogniser governs both the
        # complex-SQL gate and the SELECT classifier). It classifies as a pNN
        # analytical item carrying method/direction/fraction, so the binder can
        # build the QuantileRequest inventory and the coverage proof can gate it.
        ir = parse_sql_to_ir(
            "SELECT PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY amount) AS p FROM t", "m1")
        assert ir.has_complex_sql is False
        a = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert len(a) == 1
        assert a[0].agg_function == "p90"
        assert a[0].inner_column == "amount"
        assert a[0].quantile_meta == {
            "method": "continuous", "direction": "asc", "fraction_text": "0.9",
            "source_syntax": "ordered_set",
        }

    def test_percentile_disc_within_group_is_routable(self):
        ir = parse_sql_to_ir(
            "SELECT PERCENTILE_DISC(0.25) WITHIN GROUP (ORDER BY amount) FROM t", "m1")
        assert ir.has_complex_sql is False
        a = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert len(a) == 1
        assert a[0].agg_function == "p25"
        assert a[0].quantile_meta["method"] == "discrete"

    def test_percentile_disc_desc_carries_direction(self):
        # Reviewer §4.1: discrete DESC has no ascending equivalent; the parser
        # must carry the authored direction so the proof can require
        # direction-identical coverage (never serve DESC from ASC coverage).
        ir = parse_sql_to_ir(
            "SELECT PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY amount DESC) FROM t", "m1")
        a = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert a[0].quantile_meta == {
            "method": "discrete", "direction": "desc", "fraction_text": "0.5",
            "source_syntax": "ordered_set",
        }

    def test_non_canonical_percentile_recognised_but_unmapped(self):
        # A recognised shape with a non-canonical fraction (0.37 -> no pNN
        # column) is bound but carries the ``__quantile_unmapped__`` sentinel
        # agg_function, so the matcher finds no stat column and routes to source
        # — never a wrong serve. It is NOT flagged complex (the shape is valid).
        ir = parse_sql_to_ir(
            "SELECT PERCENTILE_CONT(0.37) WITHIN GROUP (ORDER BY amount) FROM t", "m1")
        assert ir.has_complex_sql is False
        a = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert len(a) == 1
        assert a[0].agg_function == "__quantile_unmapped__"
        assert a[0].quantile_meta["fraction_text"] == "0.37"

    def test_percentile_expression_order_key_stays_complex(self):
        # An expression (non-bare-column) order key is NOT the safe shape and
        # must stay complex -> source.
        ir = parse_sql_to_ir(
            "SELECT PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY a + b) FROM t", "m1")
        assert ir.has_complex_sql is True

    def test_percentile_in_having_stays_complex(self):
        # I1 single-inventory (Fable R1): the exemption is SELECT-projection
        # only. A percentile in HAVING is NOT inventoried, so it must stay
        # complex -> source (never served from an artifact un-inventoried).
        ir = parse_sql_to_ir(
            "SELECT dim1, SUM(amount) FROM t GROUP BY dim1 "
            "HAVING PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY amount) > 5", "m1")
        assert ir.has_complex_sql is True

    def test_percentile_in_order_by_stays_complex(self):
        ir = parse_sql_to_ir(
            "SELECT dim1 FROM t GROUP BY dim1 "
            "ORDER BY PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY amount)", "m1")
        assert ir.has_complex_sql is True

    def test_percentile_nested_in_expression_stays_complex(self):
        # PERCENTILE_CONT(...)/100 is nested, not a direct SELECT projection ->
        # not inventoried -> complex -> source.
        ir = parse_sql_to_ir(
            "SELECT PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY amount) / 100 FROM t", "m1")
        assert ir.has_complex_sql is True

    def test_median_exact_grain_reads_p50_column(self):
        ir = parse_sql_to_ir("SELECT dim1, MEDIAN(amount) AS m FROM t GROUP BY dim1", "m1")
        agg = _make_agg(["dim1"], [_make_col("amount", "p50"), _make_col("amount", "sum"), _make_row_count_col()])
        bq = _bind(ir, [("amount", "sum")], ["dim1"])
        sql = rewrite_for_aggregate(bq, agg)
        assert '"amount__p50"' in sql
        assert "NULL" not in sql.upper()
        assert "MEDIAN" not in sql.upper()

    def test_bare_quantile_default_measure_reads_exact_pNN_not_fuzzy_first_column(self):
        # Fable R3 HIGH (wrong-numbers): a BARE measure whose default_agg is a
        # quantile stat (p90) is a passthrough item; the rewriter must read the
        # EXACT (measure, default_agg) column, never the fuzzy first stored column.
        # The aggregate stores latency__sum BEFORE latency__p90, so the old fuzzy
        # (name, None) lookup would emit latency__sum AS latency (a SUM served as
        # the p90). Assert it reads latency__p90.
        ir = parse_sql_to_ir("SELECT dim1, latency FROM t GROUP BY dim1", "m1")
        agg = _make_agg(
            ["dim1"],
            [_make_col("latency", "sum"), _make_col("latency", "p90"), _make_row_count_col()],
        )
        bq = BoundQuery(
            logical_query=ir,
            model=MagicMock(),
            resolved_measures=[
                types.SimpleNamespace(name="latency", default_agg="p90", is_additive=False)
            ],
            resolved_dimensions=[types.SimpleNamespace(name="dim1")],
            resolved_filters=[],
        )
        sql = rewrite_for_aggregate(bq, agg)
        assert '"latency__p90"' in sql
        assert "latency__sum" not in sql  # the SUM column is NEVER served as p90

    def test_bare_quantile_default_measure_missing_column_fails_closed(self):
        # If the aggregate has no p90 column for a p90-default measure, the
        # rewriter must raise (router -> source), never emit a fuzzy wrong column.
        from src.rewrite.aggregate import AggregateRewriteUnsupported
        ir = parse_sql_to_ir("SELECT dim1, latency FROM t GROUP BY dim1", "m1")
        agg = _make_agg(
            ["dim1"],
            [_make_col("latency", "sum"), _make_row_count_col()],  # no p90
        )
        bq = BoundQuery(
            logical_query=ir,
            model=MagicMock(),
            resolved_measures=[
                types.SimpleNamespace(name="latency", default_agg="p90", is_additive=False)
            ],
            resolved_dimensions=[types.SimpleNamespace(name="dim1")],
            resolved_filters=[],
        )
        with pytest.raises(AggregateRewriteUnsupported):
            rewrite_for_aggregate(bq, agg)

# NOTE (F-003-07): the former ``test_percentile_cont_exact_grain_reads_p90_column``
# was removed. It hand-built a BoundQuery via the ``_bind`` helper with
# ``has_passthrough_expressions``/``has_complex_sql`` defaulted, asserting an
# aggregate-routed PERCENTILE_CONT WITHIN GROUP — a pipeline state the
# production binder never produces (WITHIN GROUP is complex SQL → passthrough,
# per shape catalog #86). The parser-level passthrough behaviour is now pinned
# by ``test_percentile_cont_within_group_is_passthrough`` above. MEDIAN (p50)
# remains the routable percentile path — see
# ``test_median_exact_grain_reads_p50_column`` below.


# ===========================================================================
# Phase E — dispersion stats (STDDEV/VAR) as exact-grain materialised columns
# ===========================================================================

class TestStatParsingAndRewrite:

    def test_stddev_samp_classified(self):
        ir = parse_sql_to_ir("SELECT STDDEV(amount) AS s FROM t", "m1")
        a = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert len(a) == 1
        assert a[0].agg_function == "stddev_samp"  # bare STDDEV == sample
        assert a[0].inner_column == "amount"

    def test_var_pop_classified(self):
        ir = parse_sql_to_ir("SELECT VAR_POP(amount) FROM t", "m1")
        a = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert len(a) == 1
        assert a[0].agg_function == "var_pop"

    def test_stddev_does_not_flag_complex_sql(self):
        """REGRESSION: STDDEV/VAR sqlglot keys (stddevsamp/variance) differ from
        the registry's canonical names; _detect_complex_sql must normalise them
        so the query is NOT forced to passthrough (which would skip routing)."""
        for fn in ("STDDEV(amount)", "STDDEV_POP(amount)", "VAR_SAMP(amount)", "VARIANCE(amount)"):
            ir = parse_sql_to_ir(f"SELECT dim1, {fn} FROM t GROUP BY dim1", "m1")
            assert ir.has_complex_sql is False, fn

    def test_stddev_exact_grain_reads_stat_column(self):
        ir = parse_sql_to_ir("SELECT dim1, STDDEV_SAMP(amount) AS s FROM t GROUP BY dim1", "m1")
        agg = _make_agg(["dim1"], [_make_col("amount", "stddev_samp"), _make_col("amount", "sum"), _make_row_count_col()])
        bq = _bind(ir, [("amount", "sum")], ["dim1"])
        sql = rewrite_for_aggregate(bq, agg)
        assert '"amount__stddev_samp"' in sql
        assert "NULL" not in sql.upper()
        # the stored column is read directly — no STDDEV function CALL remains
        assert "STDDEV(" not in sql.upper() and "STDDEV_SAMP(" not in sql.upper()

    @pytest.mark.parametrize("stat_sql,stat_type", [
        ("STDDEV_SAMP(amount)", "stddev_samp"),
        ("VAR_SAMP(amount)", "var_samp"),
        ("MEDIAN(amount)", "p50"),
    ])
    def test_non_additive_stat_refuses_coarser_grain(self, stat_sql, stat_type):
        from src.rewrite.aggregate import AggregateRewriteUnsupported

        ir = parse_sql_to_ir(f"SELECT dim1, {stat_sql} FROM t GROUP BY dim1", "m1")
        agg = _make_agg(
            ["dim1", "dim2"], [_make_col("amount", stat_type), _make_row_count_col()],
        )
        bq = _bind(ir, [("amount", "sum")], ["dim1"])
        with pytest.raises(AggregateRewriteUnsupported):
            rewrite_for_aggregate(bq, agg)

    def test_var_samp_exact_grain_reads_stat_column(self):
        ir = parse_sql_to_ir("SELECT dim1, VARIANCE(amount) AS v FROM t GROUP BY dim1", "m1")
        agg = _make_agg(["dim1"], [_make_col("amount", "var_samp"), _make_row_count_col()])
        bq = _bind(ir, [("amount", "sum")], ["dim1"])
        sql = rewrite_for_aggregate(bq, agg)
        assert '"amount__var_samp"' in sql
        assert "VARIANCE(" not in sql.upper() and "VAR_SAMP(" not in sql.upper()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("raw_sql", "measure_name", "stat_type", "expected_col", "forbidden"),
        [
            (
                'SELECT "hierarchy_a.year", COUNT(DISTINCT user_id) AS uu '
                'FROM t GROUP BY "hierarchy_a.year"',
                "user_id",
                "count_distinct",
                '"user_id__count_distinct"',
                "COUNT(",
            ),
            (
                'SELECT "hierarchy_a.year", MEDIAN(amount) AS p50 '
                'FROM t GROUP BY "hierarchy_a.year"',
                "amount",
                "p50",
                '"amount__p50"',
                "MEDIAN",
            ),
            (
                'SELECT "hierarchy_a.year", STDDEV_SAMP(amount) AS s '
                'FROM t GROUP BY "hierarchy_a.year"',
                "amount",
                "stddev_samp",
                '"amount__stddev_samp"',
                "STDDEV_SAMP(",
            ),
        ],
    )
    async def test_exact_grain_non_additive_matcher_result_rewrites_stored_column(
        self,
        raw_sql,
        measure_name,
        stat_type,
        expected_col,
        forbidden,
    ):
        """Bug-6092 guard: a committed exact-grain match for non-additive
        stored-stat families must treat canonical-equivalent raw grain names as
        exact grain and read the materialised stat column, not emit NULL or
        leave the raw aggregate function for the aggregate table."""
        ir = parse_sql_to_ir(raw_sql, "m1")
        agg = _make_agg(
            ["hierarchy_b.year"],
            [_make_col(measure_name, stat_type), _make_row_count_col()],
        )
        bq = _bind(ir, [(measure_name, stat_type)], ["hierarchy_a.year"])

        canonical_dims = [
            CanonicalDim(
                canonical_name="year",
                backing_key="uda:shared-year",
                all_names={"hierarchy_a.year", "hierarchy_b.year", "year"},
            )
        ]

        with (
            patch(
                "src.routing.aggregate_matcher.load_active_aggregates",
                new_callable=AsyncMock,
                return_value=[agg],
            ),
            patch(
                "shared.semantic.canonical_dimensions.build_canonical_dimension_list",
                new_callable=AsyncMock,
                return_value=canonical_dims,
            ),
            patch(
                "shared.semantic.canonical_dimensions.build_canonical_dimension_list_from_snapshot",
                return_value=canonical_dims,
            ),
        ):
            match = await find_best_aggregate(bq, AsyncMock())

        assert match.aggregate is agg
        assert match.logical_to_aggregate_grain == {
            "hierarchy_a.year": "hierarchy_b.year",
        }
        sql = rewrite_for_aggregate(
            bq,
            match.aggregate,
            logical_to_aggregate_grain=match.logical_to_aggregate_grain,
        )
        assert '"hierarchy_b.year" AS "hierarchy_a.year"' in sql
        assert expected_col in sql
        assert "NULL" not in sql.upper()
        assert forbidden not in sql.upper()


# ---------------------------------------------------------------------------
# Bug-5349 contract — the exact SQL the agent-service now emits for expression
# dimensions must be flagged as function grain so the binder forces the
# passthrough/source path (binder.has_function_grain). One date/time function
# and one non-date scalar function.
# ---------------------------------------------------------------------------
class TestAgentExpressionDimensionContract:
    def test_date_trunc_grain_sets_function_grain(self):
        sql = (
            'SELECT DATE_TRUNC(\'month\', "business_date") AS "business_date_month", '
            'SUM("amount") AS "amount" FROM "modelx" '
            'GROUP BY DATE_TRUNC(\'month\', "business_date") '
            'ORDER BY DATE_TRUNC(\'month\', "business_date") ASC LIMIT 1001'
        )
        ir = parse_sql_to_ir(sql, "m1")
        assert ir.has_function_grain is True

    def test_scalar_text_function_grain_sets_function_grain(self):
        sql = (
            'SELECT LOWER("city") AS "city_lower", SUM("amount") AS "amount" '
            'FROM "modelx" GROUP BY LOWER("city") ORDER BY LOWER("city") ASC LIMIT 101'
        )
        ir = parse_sql_to_ir(sql, "m1")
        assert ir.has_function_grain is True

    def test_bare_dimension_does_not_set_function_grain(self):
        sql = (
            'SELECT "country_code", SUM("amount") AS "amount" FROM "modelx" '
            'GROUP BY "country_code" ORDER BY "country_code" ASC LIMIT 101'
        )
        ir = parse_sql_to_ir(sql, "m1")
        assert ir.has_function_grain is False

    # --- Bug-5349 Phase 2/3 — WHERE / HAVING / projection / CASE expressions ---
    # The exact SQL the agent-service now emits for these clauses must parse
    # cleanly and bind to the model. None of these clauses are subqueries / CTEs
    # / windows, so the parser must NOT flag them complex-SQL-only-via-those
    # constructs; the function-on-column filters and computed projections route
    # through the source path. (Engine read-only: no parser/binder/router edit.)

    def test_where_function_on_column_parses(self):
        # EXTRACT(MONTH FROM d) = 6 in WHERE — function-on-column filter.
        sql = (
            'SELECT "country_code", SUM("amount") AS "amount" FROM "modelx" '
            'WHERE EXTRACT(MONTH FROM "business_date") = 6 '
            'GROUP BY "country_code" ORDER BY "country_code" ASC LIMIT 101'
        )
        ir = parse_sql_to_ir(sql, "m1")
        assert "country_code" in ir.requested_dimensions
        assert "amount" in ir.requested_measures

    def test_where_column_to_column_parses(self):
        sql = (
            'SELECT SUM("amount") AS "amount" FROM "modelx" '
            'WHERE "settlement_date" > "transaction_date" LIMIT 101'
        )
        ir = parse_sql_to_ir(sql, "m1")
        assert "amount" in ir.requested_measures

    def test_where_or_not_grouped_predicate_parses(self):
        sql = (
            'SELECT SUM("amount") AS "amount" FROM "modelx" '
            'WHERE ("city" = \'cairo\' OR (NOT "city" IS NULL)) LIMIT 101'
        )
        ir = parse_sql_to_ir(sql, "m1")
        # The OR/NOT grouped predicate parses and the measure binds; the grouped
        # boolean is not a subquery/CTE/window so it is not engine-complex SQL.
        assert "amount" in ir.requested_measures
        assert ir.has_complex_sql is False

    def test_having_ratio_of_aggregates_parses(self):
        sql = (
            'SELECT "category", SUM("fees") AS "fees", SUM("amount") AS "amount" '
            'FROM "modelx" GROUP BY "category" '
            'HAVING (SUM("fees") / SUM("amount")) > 0.5 '
            'ORDER BY "category" ASC LIMIT 101'
        )
        ir = parse_sql_to_ir(sql, "m1")
        assert "fees" in ir.requested_measures
        assert "amount" in ir.requested_measures

    def test_projection_case_bucket_parses(self):
        # A CASE computed projection alongside a grouping dimension.
        sql = (
            'SELECT "category", '
            'CASE WHEN "amount" > 1000 THEN \'high\' ELSE \'low\' END AS "band" '
            'FROM "modelx" GROUP BY "category" ORDER BY "category" ASC LIMIT 101'
        )
        ir = parse_sql_to_ir(sql, "m1")
        assert "category" in ir.requested_dimensions

    def test_projection_round_of_sum_parses_as_analytical(self):
        # ROUND(SUM(amount), 2) — the engine already classifies the scalar
        # wrapper around an aggregate as analytical (existing contract above).
        sql = (
            'SELECT "category", ROUND(SUM("amount"), 2) AS "amt" FROM "modelx" '
            'GROUP BY "category" ORDER BY "category" ASC LIMIT 101'
        )
        ir = parse_sql_to_ir(sql, "m1")
        assert "amount" in ir.requested_measures
        analytics = [e for e in ir.select_expressions if e.classification == "analytical"]
        assert any(e.agg_function == "sum" and e.inner_column == "amount" for e in analytics)
