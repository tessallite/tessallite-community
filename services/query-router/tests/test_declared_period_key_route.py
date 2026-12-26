"""Bug-10719: which declared period-key filters an aggregate may serve.

A whole-month date window is matched on the declared month keys, written as
exact equality/IN (``src/routing/whole_period_filters.py``). A caller can write
the same keys. They come in one of three shapes:

* combined key, any span: ``"Period" IN ('2026-08', '2026-09')``;
* cyclic month inside one year: ``"Year" = 2026 AND "Month" IN ('08', '09')``;
* cyclic month across years: ``("Year" = 2025 AND "Month" IN (...)) OR (...)``.

The first two are flat filters the parser keeps whole, so the existing grain
gate serves them from an aggregate holding those keys, with the same
predicate as the source. The third is an OR: it is admitted only on integer
keys. On text keys it stays on the source until a narrow matcher extension is
separately approved.
"""
from __future__ import annotations

from conftest import make_aggregate, make_agg_col, make_bound_query, make_dimension, make_measure
from src.parsing.sql_parser import parse_sql_to_ir
from src.rewrite.aggregate import rewrite_for_aggregate
from src.routing.safe_grain_predicate import prove_safe_grain_predicate


def _parsed(sql: str, dims: list[str], types: dict[str, str]):
    logical = parse_sql_to_ir(sql, "model-1")
    measure = make_measure("Revenue")
    bound = make_bound_query(
        [make_dimension(name) for name in dims], [measure],
        raw_sql=sql, grain=list(logical.grain),
    )
    bound.logical_query = logical
    bound.resolved_filters = list(logical.filters)
    bound.dim_type_by_name = dict(types)
    return bound, measure


def _where(rendered: str) -> str:
    return rendered.split("WHERE", 1)[1].split("GROUP BY", 1)[0].strip()


def test_combined_text_key_in_list_is_a_flat_filter_served_with_the_same_values():
    sql = (
        'SELECT SUM("Revenue") FROM modely '
        "WHERE \"Period\" IN ('2026-08', '2026-09')"
    )
    bound, measure = _parsed(sql, ["Period"], {"Period": "TEXT"})
    assert bound.logical_query.has_unresolvable_where is False
    [flt] = bound.resolved_filters
    assert (flt.dimension_name, flt.operator, flt.value) == ("Period", "in", ["2026-08", "2026-09"])

    aggregate = make_aggregate(["Period"], [make_agg_col(measure)])
    rendered = rewrite_for_aggregate(bound, aggregate, target_dialect="postgres")
    assert _where(rendered) == "\"Period\" IN ('2026-08', '2026-09')"


def test_combined_integer_key_in_list_keeps_integer_literals():
    sql = 'SELECT SUM("Revenue") FROM modely WHERE "Period" IN (202608, 202609)'
    bound, measure = _parsed(sql, ["Period"], {"Period": "INTEGER"})
    assert bound.logical_query.has_unresolvable_where is False
    aggregate = make_aggregate(["Period"], [make_agg_col(measure)])
    rendered = rewrite_for_aggregate(bound, aggregate, target_dialect="postgres")
    assert _where(rendered) == '"Period" IN (202608, 202609)'


def test_single_year_cyclic_text_month_is_flat_and_served():
    sql = (
        'SELECT SUM("Revenue") FROM modely '
        "WHERE \"Year\" = 2026 AND \"Month\" IN ('Aug', 'Sep')"
    )
    bound, measure = _parsed(sql, ["Year", "Month"], {"Year": "INTEGER", "Month": "TEXT"})
    assert bound.logical_query.has_unresolvable_where is False
    aggregate = make_aggregate(["Year", "Month"], [make_agg_col(measure)])
    rendered = rewrite_for_aggregate(bound, aggregate, target_dialect="postgres")
    where = _where(rendered)
    assert '"Year" = 2026' in where
    assert "\"Month\" IN ('Aug', 'Sep')" in where


def test_cross_year_cyclic_integer_month_is_admitted_whole():
    sql = (
        'SELECT SUM("Revenue") FROM modely '
        'WHERE ("Year" = 2025 AND "Month" IN (11, 12)) OR ("Year" = 2026 AND "Month" IN (1))'
    )
    bound, measure = _parsed(sql, ["Year", "Month"], {"Year": "INTEGER", "Month": "INTEGER"})
    assert bound.logical_query.has_unresolvable_where is True
    proved = prove_safe_grain_predicate(bound)
    assert proved is not None and proved.attributes == frozenset({"Year", "Month"})
    aggregate = make_aggregate(["Year", "Month"], [make_agg_col(measure)])
    where = _where(rewrite_for_aggregate(bound, aggregate, target_dialect="postgres"))
    assert where.count("OR") == 1
    assert "2025" in where and "2026" in where and "11, 12" in where


def test_cross_year_cyclic_text_month_stays_on_the_source():
    sql = (
        'SELECT SUM("Revenue") FROM modely '
        "WHERE (\"Year\" = 2025 AND \"Month\" IN ('Nov', 'Dec')) "
        "OR (\"Year\" = 2026 AND \"Month\" IN ('Jan'))"
    )
    bound, _ = _parsed(sql, ["Year", "Month"], {"Year": "INTEGER", "Month": "TEXT"})
    assert bound.logical_query.has_unresolvable_where is True
    assert prove_safe_grain_predicate(bound) is None
