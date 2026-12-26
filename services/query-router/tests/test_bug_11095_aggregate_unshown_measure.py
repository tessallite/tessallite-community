"""Bug-11095: an aggregate answers a sort or a condition on a measure it does not show.

``SELECT channel_name, transaction_amount FROM modely GROUP BY channel_name
ORDER BY fee_amount DESC`` matched an aggregate storing ``fee_amount__sum``;
the rewriter sorted by ``"fee_amount"``, which is not a column of the
aggregate, and the source answered "column does not exist" (shown to the user
as "a table or column this model reads is no longer present"). A bare measure
in HAVING read the stored column without re-aggregating it at a coarser grain,
and a SELECT alias in HAVING was emitted as the alias name.

Test escape: aggregate HAVING/ORDER BY tests named shown measures or written
aggregates only.
Guard: the rewritten SQL executes against a physical aggregate table and
returns the same known answer as the source rows; a measure the aggregate does
not store sends the statement to the source route.
Tier: T3 (wrong rows / query failure on the aggregate route).
"""
from __future__ import annotations

import sqlite3
import types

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
from src.rewrite.aggregate import AggregateRewriteUnsupported, rewrite_for_aggregate

pytestmark = pytest.mark.unit

# Source rows: (channel_name, city_name, transaction_amount, fee_amount).
_SOURCE = [
    ("API", "London", 10.0, 1.0),
    ("API", "Paris", 5.0, 1.0),
    ("ATM", "London", 3.0, 4.0),
    ("ATM", "Paris", 2.0, 4.0),
    ("WEB", "London", 1.0, 2.5),
]
_GRAIN = ["channel_name", "city_name"]


def _totals(index: int, by_city: bool = False) -> dict:
    out: dict = {}
    for row in _SOURCE:
        key = (row[0], row[1]) if by_city else row[0]
        out[key] = out.get(key, 0.0) + row[index]
    return out


def _rewrite(sql: str, dims: list[str], *, shown: tuple[str, ...] = ("transaction_amount",),
             stored: tuple[str, ...] = ("transaction_amount", "fee_amount")) -> str:
    measures = {name: make_measure(name) for name in ("transaction_amount", "fee_amount")}
    aggregate = make_aggregate(_GRAIN, [make_agg_col(measures[n]) for n in stored])
    aggregate.grain_physical_cols = list(_GRAIN)
    bound = make_bound_query(
        [make_dimension(d) for d in dims], [measures[n] for n in shown],
        raw_sql=sql, grain=dims,
    )
    bound.logical_query = parse_sql_to_ir(sql, "model-1", protocol="jdbc")
    return rewrite_for_aggregate(bound, aggregate, "postgres")


def _execute(rewritten: str) -> list[tuple]:
    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH DATABASE ':memory:' AS aggregates")
    conn.execute(
        "CREATE TABLE aggregates.agg_table (channel_name TEXT, city_name TEXT, "
        '"transaction_amount__sum" REAL, "fee_amount__sum" REAL)'
    )
    grouped: dict = {}
    for channel, city, amount, fee in _SOURCE:
        a, f = grouped.get((channel, city), (0.0, 0.0))
        grouped[(channel, city)] = (a + amount, f + fee)
    conn.executemany(
        "INSERT INTO aggregates.agg_table VALUES (?, ?, ?, ?)",
        [(*k, *v) for k, v in grouped.items()],
    )
    sqlite_sql = sqlglot.transpile(rewritten, read="postgres", write="sqlite")[0]
    return conn.execute(sqlite_sql).fetchall()


def test_sort_by_a_measure_that_is_not_shown_rolls_it_up():
    rows = _execute(_rewrite(
        "SELECT channel_name, transaction_amount FROM modely GROUP BY channel_name "
        "ORDER BY fee_amount DESC",
        ["channel_name"],
    ))
    fees, amounts = _totals(3), _totals(2)
    expected = sorted(fees, key=lambda c: -fees[c])
    assert [r[0] for r in rows] == expected
    assert [r[1] for r in rows] == [amounts[c] for c in expected]
    assert all(len(r) == 2 for r in rows)


def test_condition_on_a_measure_that_is_not_shown_rolls_it_up():
    rewritten = _rewrite(
        "SELECT channel_name, transaction_amount FROM modely GROUP BY channel_name "
        "HAVING fee_amount > 3",
        ["channel_name"],
    )
    # PostgreSQL rejects a stored column that is neither grouped nor
    # aggregated (SQLite, used below for the numbers, does not).
    condition = sqlglot.parse_one(rewritten, read="postgres").args["having"].this.unnest()
    assert condition == sqlglot.parse_one('SUM("fee_amount__sum") > 3', read="postgres")
    rows = _execute(rewritten)
    fees, amounts = _totals(3), _totals(2)
    assert dict(rows) == {c: amounts[c] for c in fees if fees[c] > 3}


def test_condition_and_sort_on_a_select_alias():
    rewritten = _rewrite(
        "SELECT channel_name, SUM(transaction_amount) AS t FROM modely "
        "GROUP BY channel_name HAVING t > 4 ORDER BY t",
        ["channel_name"],
    )
    # PostgreSQL rejects a SELECT alias in HAVING (SQLite does not).
    condition = sqlglot.parse_one(rewritten, read="postgres").args["having"].this.unnest()
    assert condition == sqlglot.parse_one('SUM("transaction_amount__sum") > 4', read="postgres")
    rows = _execute(rewritten)
    amounts = _totals(2)
    expected = sorted((c for c in amounts if amounts[c] > 4), key=lambda c: amounts[c])
    assert [r[0] for r in rows] == expected


def test_condition_on_a_select_alias_at_the_exact_grain():
    rewritten = _rewrite(
        "SELECT channel_name, city_name, SUM(transaction_amount) AS t FROM modely "
        "GROUP BY channel_name, city_name HAVING t > 4",
        _GRAIN,
    )
    # No GROUP BY at the exact grain: the condition is a WHERE on the stored
    # column, where a SELECT alias is not visible on any source.
    condition = sqlglot.parse_one(rewritten, read="postgres").args["where"].this.unnest()
    assert condition == sqlglot.parse_one('"transaction_amount__sum" > 4', read="postgres")
    rows = _execute(rewritten)
    amounts = _totals(2, by_city=True)
    assert {(r[0], r[1]) for r in rows} == {k for k, v in amounts.items() if v > 4}


@pytest.mark.parametrize("clause", ["ORDER BY fee_amount DESC", "HAVING fee_amount > 3"])
def test_a_measure_the_aggregate_does_not_store_goes_to_the_source(clause):
    with pytest.raises(AggregateRewriteUnsupported):
        _rewrite(
            f"SELECT channel_name, transaction_amount FROM modely GROUP BY channel_name {clause}",
            ["channel_name"], stored=("transaction_amount",),
        )


# The pocket route keeps the caller's statement and reads fact rows: a bare
# measure in a condition or a sort of a grouped statement would read one row's
# column. It is refused, and the router serves the source route.
def _pocket_bound(sql: str):
    import types as _types

    measures = [make_measure("transaction_amount"), make_measure("fee_amount")]
    for measure in measures:
        measure.source_column_id = f"c-{measure.name}"
    dimension = make_dimension("channel_name")
    dimension.source_column_id = "c-channel_name"
    bound = make_bound_query(
        [dimension], measures[:1], raw_sql=sql, grain=["channel_name"],
    )
    bound.logical_query = parse_sql_to_ir(sql, "model-1", protocol="jdbc")
    bound.deployed_shape = _types.SimpleNamespace(
        measures=measures, dimensions=[dimension],
        columns_by_id={field.source_column_id: {"column_name": field.name}
                       for field in [dimension, *measures]},
    )
    return bound


def _pocket():
    import types as _types

    from conftest import pocket_columns

    return _types.SimpleNamespace(
        id="pocket-1", physical_table_name="pk", target_schema=None,
        **pocket_columns("channel_name", "transaction_amount", "fee_amount"),
    )


@pytest.mark.parametrize("clause", [
    "ORDER BY fee_amount DESC",
    "HAVING fee_amount > 3",
    "HAVING SUM(transaction_amount) > 3 ORDER BY fee_amount",
])
def test_pocket_refuses_a_bare_measure_in_a_condition_or_sort(clause):
    from src.rewrite.pocket import PocketRewriteUnsupported, rewrite_for_pocket

    sql = (
        "SELECT channel_name, SUM(transaction_amount) AS transaction_amount "
        f"FROM test_model GROUP BY channel_name {clause}"
    )
    with pytest.raises(PocketRewriteUnsupported, match="without an aggregate"):
        rewrite_for_pocket(_pocket_bound(sql), _pocket(), "postgres")


@pytest.mark.parametrize("clause,expected", [
    ("ORDER BY SUM(fee_amount) DESC", [("ATM", 5), ("WEB", 1), ("API", 15)]),
    ("HAVING SUM(fee_amount) > 3", [("ATM", 5)]),
    ("ORDER BY transaction_amount DESC", [("API", 15), ("ATM", 5), ("WEB", 1)]),
])
def test_pocket_still_serves_an_aggregated_condition_or_sort(clause, expected):
    from src.rewrite.pocket import rewrite_for_pocket

    sql = (
        "SELECT channel_name, SUM(transaction_amount) AS transaction_amount "
        f"FROM test_model GROUP BY channel_name {clause}"
    )
    rewritten = rewrite_for_pocket(_pocket_bound(sql), _pocket(), "postgres")
    # The source name may remain as a valid relation alias. Execution with only
    # the pocket present proves table substitution and the actual group values.
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE pk (channel_name TEXT, transaction_amount NUMERIC, fee_amount NUMERIC)")
        connection.executemany("INSERT INTO pk VALUES (?,?,?)",
                               [(channel, amount, fee) for channel, _, amount, fee in _SOURCE])
        assert connection.execute(rewritten).fetchall() == expected


@pytest.mark.parametrize("nulls", ["", " NULLS FIRST"])
def test_a_select_alias_named_like_a_stored_measure_sorts_by_the_output(nulls):
    """``SELECT channel_name AS fee_amount ... ORDER BY fee_amount`` sorts by the
    output (the channel), not by the stored fee measure of the same name."""
    rewritten = _rewrite(
        "SELECT channel_name AS fee_amount, transaction_amount FROM modely "
        f"GROUP BY channel_name ORDER BY fee_amount ASC{nulls} LIMIT 1",
        ["channel_name"],
    )
    assert "fee_amount__sum" not in rewritten
    assert _execute(rewritten)[0][0] == "API"


# ---------------------------------------------------------------------------
# Bug-11223 (MO F1): the serving inventory freezes a measure to its NAME only
# (semantic/binder.py AggregateInventoryMeasure). The measure's own aggregation
# and balance behaviour come from the pinned deployed shape — never from the
# inventory record.


def _name_only(name: str):
    """The production inventory's measure record: a name, nothing else."""
    return types.SimpleNamespace(name=name)


def test_an_unshown_measure_uses_its_deployed_aggregation_not_the_inventory_default():
    """average_sale (default AVG) is stored as sum+count and not selected.
    Sorting by it must derive total/count — pre-fix the name-only inventory
    record silently meant SUM."""
    average_sale = make_measure("average_sale", default_agg="avg")
    units = make_measure("units")
    aggregate = make_aggregate(
        ["region"],
        [make_agg_col(_name_only("average_sale"), "sum"),
         make_agg_col(_name_only("average_sale"), "count"),
         make_agg_col(_name_only("units"), "sum")],
    )
    aggregate.grain_physical_cols = ["region"]
    bound = make_bound_query(
        [make_dimension("region")], [units],
        raw_sql=(
            "SELECT region, SUM(units) AS units FROM sales_model GROUP BY region "
            "ORDER BY average_sale DESC LIMIT 1"
        ),
        grain=["region"],
    )
    bound.logical_query = parse_sql_to_ir(
        "SELECT region, SUM(units) AS units FROM sales_model GROUP BY region "
        "ORDER BY average_sale DESC LIMIT 1", "model-1", protocol="jdbc",
    )
    bound.deployed_shape = types.SimpleNamespace(measures=[average_sale, units])
    rewritten = rewrite_for_aggregate(bound, aggregate, "postgres")
    order = rewritten.split("ORDER BY")[1]
    assert "average_sale__sum" in order and "average_sale__count" in order
    assert 'NULLIF' in order


@pytest.mark.parametrize("shown,clause", [
    ("units", "HAVING balance > 5"),
    # Shown under a written SUM, the bare name still means the balance. The
    # stored sum adds the dates: 500 then 10 passed "> 400" as 510.
    ("balance", "HAVING balance > 5"),
    ("balance", "HAVING COALESCE(balance, 0) > 5"),
])
def test_a_bare_balance_is_refused_on_the_aggregate_route_in_the_frozen_inventory_shape(shown, clause):
    """Bug-11215's refusal must fire in production's name-only inventory:
    the balance behaviour comes from the deployed shape."""
    balance = make_measure("balance", semi_additive_behavior="last_non_empty")
    units = make_measure("units")
    aggregate = make_aggregate(
        ["region"],
        [make_agg_col(_name_only("balance"), "sum"),
         make_agg_col(_name_only("units"), "sum")],
    )
    aggregate.grain_physical_cols = ["region"]
    sql = f"SELECT region, SUM({shown}) AS t FROM m GROUP BY region {clause}"
    bound = make_bound_query(
        [make_dimension("region")], [{"balance": balance, "units": units}[shown]],
        raw_sql=sql, grain=["region"],
    )
    bound.logical_query = parse_sql_to_ir(sql, "model-1", protocol="jdbc")
    bound.deployed_shape = types.SimpleNamespace(measures=[balance, units])
    with pytest.raises(AggregateRewriteUnsupported):
        rewrite_for_aggregate(bound, aggregate, "postgres")


# ---------------------------------------------------------------------------
# Bug-11224 (MO F2): a bare HAVING name is not an output alias — it reads the
# measure's modeled aggregation even when the SELECT writes another one.


def test_a_bare_having_measure_reads_the_modeled_aggregation_not_the_selected_one():
    """SELECT MAX(sales) AS peak ... HAVING sales > 150: the source route tests
    SUM(sales). The aggregate route must test the same statistic, or region A
    (rows 100, 100: sum 200 qualifies, max 100 does not) changes membership
    with the route."""
    sales = make_measure("sales", default_agg="sum")
    aggregate = make_aggregate(
        ["region"],
        [make_agg_col(sales, "sum"), make_agg_col(sales, "max")],
    )
    aggregate.grain_physical_cols = ["region"]
    sql = ("SELECT region, MAX(sales) AS peak FROM shop GROUP BY region "
           "HAVING sales > 150")
    bound = make_bound_query(
        [make_dimension("region")], [sales], raw_sql=sql, grain=["region"],
    )
    bound.logical_query = parse_sql_to_ir(sql, "model-1", protocol="jdbc")
    bound.deployed_shape = types.SimpleNamespace(measures=[sales])
    rewritten = rewrite_for_aggregate(bound, aggregate, "postgres")
    assert '"sales__sum" > 150' in rewritten
    assert '"sales__max" > 150' not in rewritten

    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH DATABASE ':memory:' AS aggregates")
    conn.execute(
        'CREATE TABLE aggregates.agg_table (region TEXT, "sales__sum" REAL, "sales__max" REAL)'
    )
    conn.executemany(
        'INSERT INTO aggregates.agg_table VALUES (?, ?, ?)',
        [("A", 200.0, 100.0), ("B", 120.0, 120.0)],
    )
    rows = conn.execute(sqlglot.transpile(rewritten, read="postgres", write="sqlite")[0]).fetchall()
    assert rows == [("A", 100.0)]
