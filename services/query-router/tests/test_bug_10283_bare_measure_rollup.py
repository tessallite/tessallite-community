"""Bug-10283: a bare measure rolled up from a finer aggregate is re-aggregated.

``SELECT channel_name, country_code, transaction_amount FROM modely GROUP BY
channel_name, country_code`` matched an aggregate at a finer grain (it also
keys city_name). The rewriter mapped the bare measure to the stored
``transaction_amount__sum`` column without re-aggregating it, so the source
rejected the statement ("must appear in the GROUP BY clause"). The explicit
``SUM(transaction_amount)`` form already re-aggregated.

Test escape: rollup tests used explicit aggregate functions; the bare-measure
pass-through branch was only exercised at exact grain.
Guard: the rewritten SQL executes against a physical aggregate table and
returns the same known answer as SUM over the source rows; exact grain still
reads the stored column directly.
Tier: T3 (wrong numbers / query failure on the aggregate route).
"""
from __future__ import annotations

import sqlite3

import pytest
import sqlglot

from conftest import (
    make_agg_col,
    make_aggregate,
    make_bound_query,
    make_dimension,
    make_measure,
)
from src.parsing.sql_parser import parse_sql_to_ir
from src.rewrite.aggregate import rewrite_for_aggregate

pytestmark = pytest.mark.unit

# Source rows: (channel_name, country_code, city_name, transaction_amount).
_SOURCE = [
    ("API", "GB", "London", 10.0),
    ("API", "GB", "Manchester", 5.5),
    ("API", "FR", "Paris", 7.0),
    ("ATM", "GB", "London", 3.0),
    ("ATM", "GB", "London", 2.0),
    ("ATM", "FR", "Paris", 4.25),
]


def _known_answer() -> dict[tuple[str, str], float]:
    out: dict[tuple[str, str], float] = {}
    for channel, country, _city, amount in _SOURCE:
        out[(channel, country)] = out.get((channel, country), 0.0) + amount
    return out


def _aggregate_rows() -> list[tuple[str, str, str, float]]:
    """The finer aggregate: SUM(amount) by channel, country, city."""
    grouped: dict[tuple[str, str, str], float] = {}
    for channel, country, city, amount in _SOURCE:
        key = (channel, country, city)
        grouped[key] = grouped.get(key, 0.0) + amount
    return [(*k, v) for k, v in grouped.items()]


def _rewrite(sql: str, agg_grain: list[str], dims: list[str], *, source_spelling: str | None = None) -> str:
    amount = make_measure("transaction_amount")
    aggregate = make_aggregate(agg_grain, [make_agg_col(amount)])
    aggregate.grain_physical_cols = list(agg_grain)
    bound = make_bound_query(
        [make_dimension(d) for d in dims], [amount], raw_sql=sql, grain=dims,
    )
    bound.logical_query = parse_sql_to_ir(sql, "model-1", protocol="jdbc")
    if source_spelling:
        # The binder's record of a source column name accepted for the measure.
        bound.bare_measure_inputs = {source_spelling: amount}
    return rewrite_for_aggregate(bound, aggregate, "postgres")


def _execute(rewritten: str) -> dict[tuple[str, str], float]:
    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH DATABASE ':memory:' AS aggregates")
    conn.execute(
        'CREATE TABLE aggregates.agg_table (channel_name TEXT, country_code TEXT, '
        'city_name TEXT, "transaction_amount__sum" REAL)'
    )
    conn.executemany(
        "INSERT INTO aggregates.agg_table VALUES (?, ?, ?, ?)", _aggregate_rows(),
    )
    sqlite_sql = sqlglot.transpile(rewritten, read="postgres", write="sqlite")[0]
    rows = conn.execute(sqlite_sql).fetchall()
    return {(r[0], r[1]): float(r[2]) for r in rows}


@pytest.mark.parametrize("projection,source_spelling", [
    ("transaction_amount", None),
    ("amount AS transaction_amount", "amount"),
])
def test_bare_measure_rollup_matches_source_sum(projection, source_spelling):
    """A bare measure, by its name or its accepted source column name (Bug-17088), re-aggregates."""
    sql = (
        f"SELECT channel_name, country_code, {projection} FROM modely "
        "GROUP BY channel_name, country_code"
    )
    rewritten = _rewrite(
        sql,
        ["channel_name", "country_code", "city_name"],
        ["channel_name", "country_code"],
        source_spelling=source_spelling,
    )
    assert "SUM(" in rewritten.upper()
    assert _execute(rewritten) == _known_answer()


def test_bare_measure_rollup_equals_explicit_sum_form():
    grain = ["channel_name", "country_code", "city_name"]
    dims = ["channel_name", "country_code"]
    bare = _rewrite(
        "SELECT channel_name, country_code, transaction_amount FROM modely "
        "GROUP BY channel_name, country_code",
        grain, dims,
    )
    explicit = _rewrite(
        "SELECT channel_name, country_code, SUM(transaction_amount) AS "
        "transaction_amount FROM modely GROUP BY channel_name, country_code",
        grain, dims,
    )
    assert _execute(bare) == _execute(explicit) == _known_answer()


def test_bare_measure_at_exact_grain_reads_stored_column():
    rewritten = _rewrite(
        "SELECT channel_name, country_code, city_name, transaction_amount "
        "FROM modely GROUP BY channel_name, country_code, city_name",
        ["channel_name", "country_code", "city_name"],
        ["channel_name", "country_code", "city_name"],
    )
    assert "SUM(" not in rewritten.upper()
