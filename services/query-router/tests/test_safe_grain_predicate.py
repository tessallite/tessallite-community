"""Period-window aggregate admission: the whole predicate, or the source.

Phase 1a. Integer and date comparisons combined with AND, OR and NOT may
serve from an aggregate. Functions, text, casts and lossy literals may not.
"""
from __future__ import annotations

import pytest

from conftest import make_aggregate, make_agg_col, make_bound_query, make_dimension, make_measure
from src.rewrite.aggregate import AggregateRewriteUnsupported, rewrite_for_aggregate
from src.routing.safe_grain_predicate import (
    prove_safe_grain_predicate,
    render_safe_grain_predicate,
)


def _bound(sql: str, *, types: dict[str, str], names: list[str] | None = None):
    dims = [make_dimension(name) for name in (names or list(types))]
    measure = make_measure("revenue")
    bound = make_bound_query(
        dims, [measure], raw_sql=sql, grain=list(types),
    )
    bound.logical_query.has_unresolvable_where = True
    bound.dim_type_by_name = dict(types)
    return bound


@pytest.mark.parametrize("whole_number", ["INTEGER", "int4", "int8", "INT2", "long"])
def test_cross_year_or_is_admitted_and_rendered_whole(whole_number):
    sql = (
        "SELECT year, month, SUM(revenue) FROM t "
        "WHERE (year = 2025 AND month >= 9) OR (year = 2026 AND month <= 9) "
        "GROUP BY year, month"
    )
    bound = _bound(sql, types={"year": whole_number, "month": whole_number})
    proved = prove_safe_grain_predicate(bound)
    assert proved is not None
    assert proved.attributes == frozenset({"year", "month"})
    rendered = render_safe_grain_predicate(
        proved, {"year": '"yr"', "month": '"mo"'},
    )
    assert "2025" in rendered and "2026" in rendered
    assert '"yr"' in rendered and '"mo"' in rendered
    # Both arms survive. A flat extract would have kept neither, or only one.
    assert "OR" in rendered.upper()


def test_nested_and_or_keeps_the_month_arm():
    from src.ir.logical_query import LogicalFilter

    sql = (
        "SELECT year, month, SUM(revenue) FROM t "
        "WHERE year = 2026 AND (month = 9 OR month = 10) "
        "GROUP BY year, month"
    )
    bound = _bound(sql, types={"year": "INTEGER", "month": "INTEGER"})
    bound.resolved_filters = [LogicalFilter("year", "eq", 2026)]
    proved = prove_safe_grain_predicate(bound)
    assert proved is not None
    rendered = render_safe_grain_predicate(proved, {"year": '"year"', "month": '"month"'})
    assert "9" in rendered and "10" in rendered and "2026" in rendered


def test_not_in_null_is_preserved():
    sql = "SELECT month, SUM(revenue) FROM t WHERE NOT (month NOT IN (9, NULL)) GROUP BY month"
    # NOT (month NOT IN ...) is awkward; the direct form is the contract.
    sql = "SELECT month, SUM(revenue) FROM t WHERE month NOT IN (9, NULL) GROUP BY month"
    bound = _bound(sql, types={"month": "INTEGER"})
    # NOT IN of a single column is representable today, so the flag would be
    # false and this prover must not take the query. Force the flag to prove
    # the renderer still keeps NULL when the shape is nested under OR.
    sql = (
        "SELECT year, month, SUM(revenue) FROM t "
        "WHERE year = 2026 OR month NOT IN (9, NULL) GROUP BY year, month"
    )
    bound = _bound(sql, types={"year": "INTEGER", "month": "INTEGER"})
    proved = prove_safe_grain_predicate(bound)
    assert proved is not None
    rendered = render_safe_grain_predicate(proved, {"year": '"year"', "month": '"month"'})
    assert "NULL" in rendered.upper()
    assert "9" in rendered


def test_function_on_a_grain_column_is_not_admitted():
    sql = "SELECT year, SUM(revenue) FROM t WHERE LEFT(year, 1) = '2' GROUP BY year"
    bound = _bound(sql, types={"year": "INTEGER"})
    assert prove_safe_grain_predicate(bound) is None


def test_fractional_literal_on_an_integer_is_not_admitted():
    sql = "SELECT year, SUM(revenue) FROM t WHERE year = 2025 OR year = 2025.5 GROUP BY year"
    bound = _bound(sql, types={"year": "INTEGER"})
    assert prove_safe_grain_predicate(bound) is None


def test_text_period_key_is_not_admitted_in_phase_1a():
    sql = (
        "SELECT year_month, SUM(revenue) FROM t "
        "WHERE year_month = '2025-9' OR year_month = '2025-10' GROUP BY year_month"
    )
    bound = _bound(sql, types={"year_month": "TEXT"})
    assert prove_safe_grain_predicate(bound) is None


def test_date_key_range_is_admitted():
    sql = (
        "SELECT month_start, SUM(revenue) FROM t "
        "WHERE month_start >= DATE '2025-09-01' OR month_start <= DATE '2024-01-01' "
        "GROUP BY month_start"
    )
    bound = _bound(sql, types={"month_start": "DATE"})
    proved = prove_safe_grain_predicate(bound)
    assert proved is not None
    assert proved.attributes == frozenset({"month_start"})


def test_timestamp_compared_with_a_date_is_not_admitted():
    sql = (
        "SELECT business_date, SUM(revenue) FROM t "
        "WHERE business_date >= DATE '2025-09-01' OR business_date < DATE '2026-01-01' "
        "GROUP BY business_date"
    )
    bound = _bound(sql, types={"business_date": "TIMESTAMP"})
    assert prove_safe_grain_predicate(bound) is None


def test_unknown_column_is_not_admitted():
    sql = "SELECT year, SUM(revenue) FROM t WHERE year = 2025 OR other = 1 GROUP BY year"
    bound = _bound(sql, types={"year": "INTEGER"})
    assert prove_safe_grain_predicate(bound) is None


def test_rewrite_emits_both_or_arms():
    sql = (
        "SELECT year, month, SUM(revenue) FROM t "
        "WHERE (year = 2025 AND month >= 9) OR (year = 2026 AND month <= 9) "
        "GROUP BY year, month"
    )
    bound = _bound(sql, types={"year": "INTEGER", "month": "INTEGER"})
    measure = bound.resolved_measures[0]
    aggregate = make_aggregate(
        ["year", "month"], [make_agg_col(measure)],
    )
    aggregate.grain_physical_cols = ["yr", "mo"]
    rendered = rewrite_for_aggregate(bound, aggregate, target_dialect="postgres")
    assert "2025" in rendered and "2026" in rendered
    assert "OR" in rendered.upper()
    assert '"yr"' in rendered and '"mo"' in rendered


def test_rewrite_refuses_an_unproved_predicate():
    sql = "SELECT year, SUM(revenue) FROM t WHERE LEFT(year, 1) = '2' GROUP BY year"
    bound = _bound(sql, types={"year": "INTEGER"})
    measure = bound.resolved_measures[0]
    aggregate = make_aggregate(["year"], [make_agg_col(measure)])
    with pytest.raises(AggregateRewriteUnsupported):
        rewrite_for_aggregate(bound, aggregate, target_dialect="postgres")
