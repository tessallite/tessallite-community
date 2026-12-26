"""Bug-11096: a Top N that ranks empty values last keeps the aggregate route.

The XMLA gateway sends Excel's Top 10 as ``ORDER BY m DESC NULLS LAST LIMIT n``
(Analysis Services ranks an empty value after the members with a value). The
parser cannot carry a NULL placement in its (name, direction) sort, so the
aggregate matcher sent every such statement to the source route. The aggregate
rewriter now reproduces the placement and the statement stays accelerated.

Test escape: the NULL-placement tests (Bug-10794) proved the source fallback
only. Guard: the rewritten statement is executed on a physical aggregate table
with an empty member and returns the Top N Analysis Services returns.
Tier: T3 (wrong members in a Top N).
"""
from __future__ import annotations

import sqlite3

import pytest
import sqlglot

from conftest import make_agg_col, make_aggregate, make_bound_query, make_dimension, make_measure
from src.parsing.sql_parser import parse_sql_to_ir
from src.rewrite.aggregate import AggregateRewriteUnsupported, rewrite_for_aggregate

pytestmark = pytest.mark.unit

_ROWS = [("2024", None), ("2025", 10.0), ("2026", 42.0), ("2027", 7.0)]


def _rewrite(sql: str, dialect: str = "postgres") -> str:
    measure = make_measure("prior")
    aggregate = make_aggregate(["year"], [make_agg_col(measure)])
    aggregate.grain_physical_cols = ["year"]
    bound = make_bound_query([make_dimension("year")], [measure], raw_sql=sql, grain=["year"])
    bound.logical_query = parse_sql_to_ir(sql, "model-1", protocol="jdbc")
    return rewrite_for_aggregate(bound, aggregate, dialect)


def _execute(rewritten: str) -> list[str]:
    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH DATABASE ':memory:' AS aggregates")
    conn.execute('CREATE TABLE aggregates.agg_table (year TEXT, "prior__sum" REAL)')
    conn.executemany("INSERT INTO aggregates.agg_table VALUES (?, ?)", _ROWS)
    sqlite_sql = sqlglot.transpile(rewritten, read="postgres", write="sqlite")[0]
    return [row[0] for row in conn.execute(sqlite_sql).fetchall()]


@pytest.mark.parametrize(("sort", "expected"), [
    ("DESC NULLS LAST", ["2026", "2025"]),
    ("ASC NULLS FIRST", ["2024", "2027"]),
])
def test_top_and_bottom_n_rank_the_empty_member_like_analysis_services(sort, expected):
    rewritten = _rewrite(
        f"SELECT year, prior FROM test_model GROUP BY year ORDER BY prior {sort} LIMIT 2"
    )
    assert f'ORDER BY "prior" {sort}' in rewritten
    assert _execute(rewritten) == expected


def test_a_sort_expression_is_left_to_the_source_route():
    with pytest.raises(AggregateRewriteUnsupported):
        _rewrite(
            "SELECT year, prior FROM test_model GROUP BY year "
            "ORDER BY prior * 2 DESC LIMIT 2"
        )


# Bug-11183: the XMLA gateway ranks an empty value as zero, as Analysis
# Services does (``ORDER BY COALESCE(m, 0)``); the aggregate route keeps it.
_SIGNED = [("2024", None), ("2025", 10.0), ("2026", -5.0), ("2027", 7.0)]


@pytest.mark.parametrize(("sort", "expected"), [
    ("DESC", ["2025", "2027", "2024"]),   # empty (0) above -5
    ("ASC", ["2026", "2024", "2027"]),
])
def test_an_empty_member_ranks_as_zero(sort, expected):
    rewritten = _rewrite(
        f"SELECT year, prior FROM test_model GROUP BY year ORDER BY COALESCE(prior, 0) {sort} LIMIT 3"
    )
    assert 'COALESCE("prior__sum", 0)' in rewritten
    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH DATABASE ':memory:' AS aggregates")
    conn.execute('CREATE TABLE aggregates.agg_table (year TEXT, "prior__sum" REAL)')
    conn.executemany("INSERT INTO aggregates.agg_table VALUES (?, ?)", _SIGNED)
    sqlite_sql = sqlglot.transpile(rewritten, read="postgres", write="sqlite")[0]
    assert [r[0] for r in conn.execute(sqlite_sql).fetchall()] == expected


def _rewrite_multi(sql: str, stats: list[str]) -> str:
    measure = make_measure("revenue")
    aggregate = make_aggregate(["country"], [make_agg_col(measure, s) for s in stats])
    aggregate.grain_physical_cols = ["country"]
    bound = make_bound_query([make_dimension("country")], [measure], raw_sql=sql, grain=["country"])
    bound.logical_query = parse_sql_to_ir(sql, "model-1", protocol="jdbc")
    return rewrite_for_aggregate(bound, aggregate, "postgres")


def test_a_coalesce_sort_uses_the_selected_statistic():
    """Bug-11216 (GR2-02): MAX is displayed, so COALESCE(revenue, 0) ranks by
    MAX — the projection and the ranking key read one stored statistic, the
    same value the source route's output-expression expansion uses."""
    rewritten = _rewrite_multi(
        "SELECT country, MAX(revenue) FROM sales GROUP BY country "
        "ORDER BY COALESCE(revenue, 0) DESC LIMIT 1",
        ["sum", "max"],
    )
    assert 'COALESCE("revenue__max", 0)' in rewritten
    assert "revenue__sum" not in rewritten.split("ORDER BY")[1]


def test_a_coalesce_sort_uses_the_default_when_it_is_the_selected_statistic():
    rewritten = _rewrite_multi(
        "SELECT country, SUM(revenue) FROM sales GROUP BY country "
        "ORDER BY COALESCE(revenue, 0) DESC LIMIT 1",
        ["sum", "max"],
    )
    assert 'COALESCE("revenue__sum", 0)' in rewritten


def test_a_coalesce_sort_is_refused_when_several_statistics_are_selected():
    """The group's value is ambiguous: the source route answers."""
    with pytest.raises(AggregateRewriteUnsupported):
        _rewrite_multi(
            "SELECT country, MAX(revenue), MIN(revenue) FROM sales GROUP BY country "
            "ORDER BY COALESCE(revenue, 0) DESC LIMIT 1",
            ["sum", "max", "min"],
        )


@pytest.mark.parametrize("dialect", ["postgres", "bigquery", "spark"])
@pytest.mark.parametrize("sort", [
    "prior ASC", "prior DESC", "prior ASC NULLS FIRST", "prior DESC NULLS LAST",
    "2 ASC", "total DESC", "prior ASC, year DESC NULLS LAST",
    "COALESCE(prior, 0) DESC",
])
def test_aggregate_order_preserves_each_canonical_null_placement(dialect, sort):
    """Bug-11306: target defaults must not change Top N membership.

    Parsed effective placements are the contract, including aliases, ordinals
    and mixed keys. PostgreSQL-only or explicitly placed inputs missed the
    ordinary BigQuery/Spark path.
    """
    sql = (
        "SELECT year, prior AS total FROM test_model GROUP BY year "
        f"ORDER BY {sort} LIMIT 2"
    )
    rewritten = _rewrite(sql, dialect)
    canonical = sqlglot.parse_one(sql, read="postgres").args["order"]
    actual = sqlglot.parse_one(rewritten, read=dialect).args["order"]
    assert [bool(key.args.get("desc")) for key in actual.expressions] == [
        bool(key.args.get("desc")) for key in canonical.expressions
    ]
    assert [key.args.get("nulls_first") for key in actual.expressions] == [
        key.args.get("nulls_first") for key in canonical.expressions
    ]
