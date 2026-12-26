"""The same question on every route: the same answer, or the route declines.

A question can be answered from the source, from an aggregate (at its exact
grain, or rolled up from a finer grain) and from a pocket. Each route applies
the calculation rules in its own code path. This file asks the same questions
of all of them over the same rows, on PostgreSQL, and compares the rows that
come back.

A route may decline; it may never answer differently. Every case therefore
pins which routes serve it. A route that starts to decline, or starts to
serve, fails here and must be pinned on purpose: a case cannot pass because
every route silently went to the source.

The router, binder and rewriters are the product's own. The model comes from
``test_bug_10957_inventory_never_changes_answers``; the aggregate and the
pocket are built from the fact rows below, which hold NULL amounts, a group
whose amounts are all NULL, repeated customers and unequal group sizes.

Bug-19461, Bug-19459. Tier: T3 (wrong numbers).
"""
from __future__ import annotations

import copy
import os
import re
import types
from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

import test_bug_10957_inventory_never_changes_answers as shop
from conftest import make_agg_col, make_aggregate, pocket_columns
from src.ir.logical_query import SemanticBindingError, UnsupportedSQL

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

JAN, FEB = date(2025, 1, 31), date(2025, 2, 28)

# (sale_date, region, city, customer, amount, bal)
FACT = [
    (JAN, "EU", "Paris", "c1", 10, 100),
    (JAN, "EU", "Paris", "c2", 25, 50),
    (FEB, "EU", "Paris", "c1", 30, 120),
    (FEB, "EU", "Paris", None, None, None),
    (FEB, "EU", "Rome", "c1", 100, 70),
    (JAN, "EU", "Rome", "c2", 7, 5),
    (JAN, "US", "Austin", "c3", 7, 10),
    (FEB, "US", "Austin", "c3", 9, 30),
    (FEB, "US", "Boston", "c3", 50, 5),
    (FEB, "US", "Boston", "c4", 2, 8),
    (JAN, "US", "Boston", "c5", None, None),
    # One city with one amount (no sample deviation), one with none.
    (JAN, "AP", "Osaka", "c6", 40, 3),
    (FEB, "AP", "Perth", "c7", None, None),
    # A region without any amount.
    (JAN, "ZZ", "Nowhere", None, None, None),
]
FACT_COLUMNS = (
    "sale_date date, sale_month text, region text, city text, customer text, "
    "amount numeric, bal numeric, ship_date date, sale_year text, ship_year text"
)

# Calculated once per row, then summed: total and largest amount of the row.
SQUARES = shop._measure(
    "squares", "sum", None, expression='measure("total") * measure("max_amount")',
)
SQUARES.calc_agg_mode = "per_row_then_aggregate"
# Calculated from the finished figures of the group.
MARGIN = shop._measure(
    "margin", "sum", None, expression='measure("total") - measure("buyers")',
)
MARGIN.calc_agg_mode = "expression_as_written"
ORDERS = shop._measure("orders", "count", shop.label_id("c-amount"))
MEASURES = [*shop.MEASURES, ORDERS, SQUARES, MARGIN]
BY_NAME = {measure.name: measure for measure in MEASURES}

STORED = [
    ("total", "sum", "SUM(amount)"),
    ("total", "count", "COUNT(amount)"),
    ("total", "min", "MIN(amount)"),
    ("total", "max", "MAX(amount)"),
    ("total", "count_distinct", "COUNT(DISTINCT amount)"),
    ("total", "stddev_samp", "STDDEV_SAMP(amount)"),
    ("total", "stddev_pop", "STDDEV_POP(amount)"),
    ("total", "var_samp", "VAR_SAMP(amount)"),
    ("total", "var_pop", "VAR_POP(amount)"),
    ("total", "p50", "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY amount)"),
    ("avg_amount", "sum", "SUM(amount)"),
    ("avg_amount", "count", "COUNT(amount)"),
    ("avg_amount", "avg", "AVG(amount)"),
    ("min_amount", "min", "MIN(amount)"),
    ("max_amount", "max", "MAX(amount)"),
    ("orders", "count", "COUNT(amount)"),
    ("buyers", "count_distinct", "COUNT(DISTINCT customer)"),
    ("median_amount", "p50", "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY amount)"),
    ("closing", "sum", "SUM(bal)"),
    ("squares", "sum", "SUM(amount * amount)"),
]
AGGREGATE = make_aggregate(
    ["region", "city"],
    [make_agg_col(BY_NAME[name], stat) for name, stat, _sql in STORED]
    + [types.SimpleNamespace(measure=None, stat_type="count", physical_col_name="__row_count__count")],
    agg_id="agg-city", physical_table_name="agg_city", target_schema="main",
)
POCKET = types.SimpleNamespace(
    id="pocket", model_id=shop.label_id("m1"), status="fresh", query_fingerprint="fp",
    last_refresh_at=AGGREGATE.last_refreshed_at, predicates=[],
    physical_table_name="main.pk_shop", target_schema=None,
    **pocket_columns(*(column.split()[0] for column in FACT_COLUMNS.split(", "))),
)
TABLE = {"aggregate": "agg_city", "pocket": "pk_shop", "source": "shop_fact"}

EXACT, FINER, SAVED_ROWS = "exact aggregate", "finer aggregate", "pocket"
EVERY = {EXACT, FINER, SAVED_ROWS}
STORED_ONLY = {EXACT, FINER}

# case -> (question, the routes that serve it). ``{g}`` is the grouping:
# ``region, city`` for the exact aggregate, ``region`` for the finer one.
_G = "FROM shop GROUP BY {g}"
_H = "SELECT {g}, SUM(total) AS v " + _G + " HAVING "
_O = "SELECT {g}, SUM(total) AS v " + _G + " ORDER BY "
CASES = {
    # A measure named without a function: its own aggregation.
    "sum": ("SELECT {g}, total " + _G, STORED_ONLY),
    "count": ("SELECT {g}, orders " + _G, STORED_ONLY),
    "average": ("SELECT {g}, avg_amount " + _G, STORED_ONLY),
    "minimum": ("SELECT {g}, min_amount " + _G, {EXACT}),
    "maximum": ("SELECT {g}, max_amount " + _G, {EXACT}),
    "distinct count": ("SELECT {g}, buyers " + _G, {EXACT}),
    "median measure": ("SELECT {g}, median_amount " + _G, {EXACT}),
    "closing balance": ("SELECT {g}, closing " + _G, set()),
    "calculated as written": ("SELECT {g}, per_buyer " + _G, {EXACT}),
    "calculated per row": ("SELECT {g}, squares " + _G, {EXACT}),
    # Bug-10307: a condition on a measure picks rows before they are grouped,
    # so a table of group totals never answers it.
    "rows picked by a measure": (
        "SELECT {g}, SUM(total) AS v, COUNT(*) AS n FROM shop WHERE total > 9 GROUP BY {g}",
        {SAVED_ROWS}),
    "rows and groups picked by a measure": (
        "SELECT {g}, SUM(total) AS v FROM shop WHERE total > 9 GROUP BY {g} HAVING SUM(total) > 40",
        {SAVED_ROWS}),
    # A written function.
    "written sum": ("SELECT {g}, SUM(total) AS v " + _G, EVERY),
    "written count": ("SELECT {g}, COUNT(total) AS v " + _G, EVERY),
    "written average": ("SELECT {g}, AVG(total) AS v " + _G, EVERY),
    "written minimum": ("SELECT {g}, MIN(total) AS v " + _G, EVERY),
    "written maximum": ("SELECT {g}, MAX(total) AS v " + _G, EVERY),
    "written distinct count": ("SELECT {g}, COUNT(DISTINCT total) AS v " + _G, {EXACT, SAVED_ROWS}),
    "row count": ("SELECT {g}, COUNT(*) AS v " + _G, EVERY),
    "STDDEV": ("SELECT {g}, STDDEV(total) AS v " + _G, {EXACT, SAVED_ROWS}),
    "STDDEV_SAMP": ("SELECT {g}, STDDEV_SAMP(total) AS v " + _G, {EXACT, SAVED_ROWS}),
    "STDDEV_POP": ("SELECT {g}, STDDEV_POP(total) AS v " + _G, {EXACT, SAVED_ROWS}),
    "VARIANCE": ("SELECT {g}, VARIANCE(total) AS v " + _G, {EXACT, SAVED_ROWS}),
    "VAR_SAMP": ("SELECT {g}, VAR_SAMP(total) AS v " + _G, {EXACT, SAVED_ROWS}),
    "VAR_POP": ("SELECT {g}, VAR_POP(total) AS v " + _G, {EXACT, SAVED_ROWS}),
    "MEDIAN": ("SELECT {g}, MEDIAN(total) AS v " + _G, {EXACT, SAVED_ROWS}),
    "PERCENTILE_CONT": (
        "SELECT {g}, PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY total) AS v " + _G, {SAVED_ROWS}),
    "written sum of a balance": ("SELECT {g}, SUM(closing) AS v " + _G, {EXACT, SAVED_ROWS}),
    "ratio": ("SELECT {g}, SUM(total) / COUNT(total) AS v " + _G, EVERY),
    "several functions": (
        "SELECT {g}, MIN(total) AS a, MAX(total) AS b, AVG(total) AS c " + _G, EVERY),
    "distinct count inside a difference": (
        "SELECT {g}, SUM(total) - COUNT(DISTINCT total) AS v " + _G, {EXACT, SAVED_ROWS}),
    # A deviation inside a calculation: summary tables decline it.
    "sum minus a deviation": ("SELECT {g}, SUM(total) - STDDEV(total) AS v " + _G, {SAVED_ROWS}),
    "sum minus a population deviation": (
        "SELECT {g}, SUM(total) - STDDEV_POP(total) AS v " + _G, {SAVED_ROWS}),
    "deviation or the sum": (
        "SELECT {g}, COALESCE(STDDEV(total), SUM(total)) AS v " + _G, {SAVED_ROWS}),
    "sum minus a deviation of an expression": (
        "SELECT {g}, SUM(total) - STDDEV(total * 2) AS v " + _G, {SAVED_ROWS}),
    "variance per row": ("SELECT {g}, VARIANCE(total) / COUNT(*) AS v " + _G, {SAVED_ROWS}),
    "rounded deviation": ("SELECT {g}, ROUND(STDDEV(total), 1) AS v " + _G, {SAVED_ROWS}),
    "sum when the deviation is large": (
        "SELECT {g}, CASE WHEN STDDEV(total) > 5 THEN SUM(total) END AS v " + _G, {SAVED_ROWS}),
    # COUNT of a constant counts rows; of a negated measure, its values.
    "count of a negative number": ("SELECT {g}, COUNT(-1) AS v " + _G, EVERY),
    "count of a bracketed negative number": ("SELECT {g}, COUNT(-(1)) AS v " + _G, {SAVED_ROWS}),
    "count of a doubly negated number": ("SELECT {g}, COUNT(-(-1)) AS v " + _G, {SAVED_ROWS}),
    "count of a negated measure": ("SELECT {g}, COUNT(-total) AS v " + _G, {SAVED_ROWS}),
    "count of a bracketed negated measure": (
        "SELECT {g}, COUNT(-(total)) AS v " + _G, {SAVED_ROWS}),
    "count of a doubly negated measure": ("SELECT {g}, COUNT(-(-total)) AS v " + _G, {SAVED_ROWS}),
    "sum plus the count of a negated measure": (
        "SELECT {g}, SUM(total) + COUNT(-total) AS v " + _G, {SAVED_ROWS}),
    "sum plus the count of a negative number": (
        "SELECT {g}, SUM(total) + COUNT(-1) AS v " + _G, EVERY),
    # A function written over a measure that declares another one.
    "SUM of an average measure": ("SELECT {g}, SUM(avg_amount) AS v " + _G, EVERY),
    "COUNT of a count measure": ("SELECT {g}, COUNT(orders) AS v " + _G, EVERY),
    "SUM of a maximum measure": ("SELECT {g}, SUM(max_amount) AS v " + _G, {SAVED_ROWS}),
    "SUM of a per-row calculation": ("SELECT {g}, SUM(squares) AS v " + _G, {EXACT}),
    "AVG of a per-row calculation": ("SELECT {g}, AVG(squares) AS v " + _G, set()),
    # Bug-19473: a function no summary table stores, inside a calculation.
    "sum minus a correlation": (
        "SELECT {g}, SUM(total) - CORR(total, total) AS v " + _G, {SAVED_ROWS}),
    "row count plus a correlation": (
        "SELECT {g}, COUNT(*) + CORR(total, total) AS v " + _G, {SAVED_ROWS}),
    "sum plus a wrapped regression slope": (
        "SELECT {g}, SUM(total) + COALESCE(REGR_SLOPE(total, total), 0) AS v " + _G,
        {SAVED_ROWS}),
    "sum minus a test of any row": (
        "SELECT {g}, SUM(total) - CASE WHEN BOOL_OR(total > 9) THEN 1 ELSE 0 END AS v " + _G,
        {SAVED_ROWS}),
    "sum minus a percentile": (
        "SELECT {g}, SUM(total) - PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY total) AS v " + _G,
        set()),
    # A WHERE condition on a measure reads the value of each row. The refused
    # forms are in REFUSED_ROW_FILTERS.
    "WHERE on a measure, no grouping": ("SELECT SUM(total) AS v FROM shop WHERE total > 9", {SAVED_ROWS}),
    "WHERE on a measure or a field": (
        "SELECT {g}, SUM(total) AS v FROM shop WHERE total > 9 OR region = 'US' GROUP BY {g}",
        {SAVED_ROWS}),
    "WHERE NOT on a measure": (
        "SELECT {g}, SUM(total) AS v FROM shop WHERE NOT (total > 9) GROUP BY {g}", {SAVED_ROWS}),
    "WHERE on a calculation over a measure": (
        "SELECT {g}, SUM(total) AS v FROM shop WHERE total + 0 > 9 GROUP BY {g}", {SAVED_ROWS}),
    # Bug-19479: the measure is named in the condition and nowhere else, so no
    # accelerator is matched on it and the source answers.
    "WHERE on a calculation over a measure not shown": (
        "SELECT {g}, COUNT(*) AS n FROM shop WHERE total + 0 > 9 GROUP BY {g}", set()),
    # HAVING on the shown measure.
    "HAVING shown sum": (_H + "SUM(total) > 40", EVERY),
    "HAVING shown sum is NULL": (_H + "SUM(total) IS NULL", EVERY),
    "HAVING shown measure": (_H + "total > 40", STORED_ONLY),
    "HAVING shown average measure": (
        "SELECT {g}, avg_amount " + _G + " HAVING avg_amount > 20", STORED_ONLY),
    "HAVING shown maximum measure": (
        "SELECT {g}, max_amount " + _G + " HAVING max_amount > 45", {EXACT}),
    # HAVING on something the question does not show.
    "HAVING average": (_H + "AVG(total) > 20", EVERY),
    "HAVING minimum": (_H + "MIN(total) > 8", EVERY),
    "HAVING maximum": (_H + "MAX(total) > 45", EVERY),
    "HAVING count": (_H + "COUNT(total) > 1", EVERY),
    "HAVING an empty count": (_H + "COUNT(total) = 0", EVERY),
    "HAVING row count": (_H + "COUNT(*) > 2", EVERY),
    "HAVING count of a negative number": (_H + "COUNT(-1) > 2", EVERY),
    "HAVING count of a negated measure": (_H + "COUNT(-total) > 2", {SAVED_ROWS}),
    "HAVING distinct count": (_H + "COUNT(DISTINCT total) > 1", {EXACT, SAVED_ROWS}),
    "HAVING STDDEV": (_H + "STDDEV(total) > 5", {EXACT, SAVED_ROWS}),
    "HAVING STDDEV_SAMP": (_H + "STDDEV_SAMP(total) > 5", {EXACT, SAVED_ROWS}),
    "HAVING STDDEV_POP": (_H + "STDDEV_POP(total) > 5", {EXACT, SAVED_ROWS}),
    "HAVING VARIANCE": (_H + "VARIANCE(total) > 40", {EXACT, SAVED_ROWS}),
    "HAVING VAR_SAMP": (_H + "VAR_SAMP(total) > 40", {EXACT, SAVED_ROWS}),
    "HAVING VAR_POP": (_H + "VAR_POP(total) > 40", {EXACT, SAVED_ROWS}),
    # Bug-19469: the median reads the measure's rows, not its total per group.
    "HAVING median": (_H + "MEDIAN(total) > 9", {SAVED_ROWS}),
    "HAVING shown median": (
        "SELECT {g}, MEDIAN(total) AS v " + _G + " HAVING MEDIAN(total) > 9", {SAVED_ROWS}),
    "HAVING median, sum named as its measure": (
        "SELECT {g}, SUM(total) AS total " + _G + " HAVING MEDIAN(total) > 9", {SAVED_ROWS}),
    "HAVING unshown distinct count measure": (_H + "buyers > 1", {EXACT}),
    "HAVING unshown per-row calculation": (_H + "squares > 1000", STORED_ONLY),
    "HAVING unshown calculation as written": (_H + "per_buyer > 20", set()),
    "HAVING sum of a balance": (_H + "SUM(closing) > 20", STORED_ONLY),
    "HAVING without a shown measure": (
        "SELECT {g} " + _G + " HAVING SUM(total) > 40", STORED_ONLY),
    # ORDER BY. The grouping breaks ties, so the order is part of the answer.
    "ORDER BY shown alias": (_O + "v DESC NULLS LAST, {g}", EVERY),
    "ORDER BY shown measure": (_O + "total DESC NULLS LAST, {g}", STORED_ONLY),
    "ORDER BY shown function": (_O + "SUM(total) DESC NULLS LAST, {g}", {SAVED_ROWS}),
    "ORDER BY unshown function": (_O + "MAX(total) NULLS FIRST, {g}", {SAVED_ROWS}),
    "ORDER BY unshown deviation": (_O + "STDDEV(total) DESC NULLS LAST, {g}", {SAVED_ROWS}),
    "ORDER BY unshown distinct count measure": (_O + "buyers DESC NULLS LAST, {g}", {EXACT}),
    "ORDER BY unshown maximum measure": (
        "SELECT {g}, avg_amount " + _G + " ORDER BY max_amount DESC NULLS LAST, {g}", STORED_ONLY),
}


@pytest.fixture
async def database():
    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not url:
        pytest.skip("TESSALLITE_VERSIONING_DB_URL is not set")
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            # The model names its tables in ``main``. Everything is created in
            # one transaction that is never committed.
            await conn.execute(text("CREATE SCHEMA main"))
            await conn.execute(text("SET LOCAL search_path TO main"))
            await conn.execute(text(f"CREATE TABLE shop_fact ({FACT_COLUMNS})"))
            for day, region, city, customer, amount, bal in FACT:
                ship = FEB if day == JAN else JAN
                await conn.execute(
                    text("INSERT INTO shop_fact VALUES (:d, :m, :r, :c, :cu, :a, :b, :s, :y, :sy)"),
                    {"d": day, "m": f"{day:%Y-%m}", "r": region, "c": city, "cu": customer,
                     "a": amount, "b": bal, "s": ship, "y": f"{day:%Y}", "sy": f"{ship:%Y}"},
                )
            stored = ", ".join(f'{sql} AS "{name}__{stat}"' for name, stat, sql in STORED)
            await conn.execute(text(
                f'CREATE TABLE agg_city AS SELECT region, city, {stored}, '
                'COUNT(*) AS "__row_count__count" FROM shop_fact GROUP BY region, city'
            ))
            await conn.execute(text("CREATE TABLE pk_shop AS SELECT * FROM shop_fact"))
            yield conn
            await conn.rollback()
    finally:
        await engine.dispose()


@pytest.fixture(autouse=True)
def _model(monkeypatch):
    """The shop model with the measures above. The aggregate's table is read
    back from what the aggregate declares, as built in ``database``."""
    monkeypatch.setattr(shop, "MEASURES", MEASURES)
    held = [*AGGREGATE.grain, *(column.physical_col_name for column in AGGREGATE.columns)]
    monkeypatch.setattr(shop, "_catalogue", lambda statement, params: (
        held if "information_schema.columns" in statement else [1]
    ))


async def _answer(conn, sql: str, **inventory):
    decision = await shop._route(sql, **inventory)
    rows = [tuple(row) for row in await conn.execute(text(decision.rewritten_query))]
    if " ORDER BY " not in sql.split(" GROUP BY ")[-1]:
        rows.sort(key=str)
    return decision, rows


def _questions():
    for name, (question, served) in CASES.items():
        for route, grouping, inventory in (
            (EXACT, "region, city", {"aggregates": [AGGREGATE]}),
            (FINER, "region", {"aggregates": [AGGREGATE]}),
            (SAVED_ROWS, "region", {"pocket": POCKET}),
        ):
            serves = route in served
            yield pytest.param(
                question.format(g=grouping), inventory, serves,
                id=f"{name}-{route}-{'serves' if serves else 'declines'}",
            )


@pytest.mark.parametrize(("sql", "inventory", "serves"), _questions())
async def test_every_route_gives_the_answer_of_the_source(database, sql, inventory, serves):
    source, expected = await _answer(database, sql)
    assert source.route_type == "source"
    assert expected, "the question must return rows, or the comparison proves nothing"

    routed, rows = await _answer(database, sql, **inventory)
    accelerator = "pocket" if "pocket" in inventory else "aggregate"
    assert routed.route_type == (accelerator if serves else "source"), (
        routed.reason, routed.aggregate_skipped_reasons, routed.pocket_skipped_reason,
    )
    assert TABLE[routed.route_type] in routed.rewritten_query
    assert rows == expected, routed.rewritten_query


# Standard SQL over a calculated measure. ``{m}`` is the measure and ``{t}`` its
# relation: the model for Tessallite, and for PostgreSQL the same rows with the
# measure written as a column (one row per fact row for ``squares``, one row
# per region and city for ``margin``, which is calculated from finished sums).
CALCULATED = {
    "squares": "(SELECT *, amount * amount AS squares, amount AS total FROM shop_fact) shop",
    "margin": "(SELECT region, city, SUM(amount) AS total, "
              "SUM(amount) - COUNT(DISTINCT customer) AS margin "
              "FROM shop_fact GROUP BY region, city) shop",
}
_CG = " FROM {t} GROUP BY region, city"
CALCULATED_SQL = {
    "FILTER": "SELECT region, city, SUM({m}) FILTER (WHERE region <> 'EU') AS v" + _CG,
    "COUNT FILTER on itself": "SELECT region, city, COUNT({m}) FILTER (WHERE {m} > 30) AS v" + _CG,
    "median": "SELECT region, city, PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {m}) AS v" + _CG,
    "mode": "SELECT region, city, MODE() WITHIN GROUP (ORDER BY {m}) AS v" + _CG,
    "any": "SELECT region, city, BOOL_OR({m} > 30) AS v" + _CG,
    "array": "SELECT region, city, ARRAY_LENGTH(ARRAY_AGG({m}), 1) AS v" + _CG,
    "SUM DISTINCT": "SELECT region, city, SUM(DISTINCT {m}) AS v" + _CG,
    "COALESCE inside": "SELECT region, city, COUNT(COALESCE({m}, 0)) AS v" + _CG,
    "CASE inside": "SELECT region, city, SUM(CASE WHEN {m} > 30 THEN {m} ELSE 0 END) AS v" + _CG,
    "arithmetic inside": "SELECT region, city, 100 - SUM(10 - {m}) AS v" + _CG,
    "rounded": "SELECT region, city, ROUND(SUM({m}) / 7, 1) AS v" + _CG,
    "empty as zero": "SELECT region, city, COALESCE(SUM({m}), 0) AS v" + _CG,
    # The formula of the measure is one operand: x - (a - b).
    "difference": "SELECT region, city, SUM(total) - SUM({m}) AS v" + _CG,
    "constant minus": "SELECT region, city, 100 - SUM({m}) AS v" + _CG,
    "deviation in arithmetic": "SELECT region, city, COALESCE(STDDEV({m}), 0) + SUM({m}) AS v" + _CG,
    "HAVING": "SELECT region, city" + _CG + " HAVING SUM({m} * 2) > 60",
    "HAVING CASE": (
        "SELECT region, city" + _CG + " HAVING SUM(CASE WHEN {m} > 30 THEN {m} ELSE 0 END) > 0"),
    "ORDER BY": "SELECT region, city" + _CG + " ORDER BY MAX(ABS({m})) DESC NULLS LAST, region, city",
    "subquery": (
        "SELECT AVG(q.v) AS v, COUNT(q.v) AS n FROM (SELECT region, city, SUM({m}) AS v" + _CG + ") q"),
    "CTE": (
        "WITH q AS (SELECT region, city, COUNT({m}) AS v" + _CG + ") SELECT region, SUM(v) AS v "
        "FROM q GROUP BY region"),
    "window": (
        "SELECT region, city, SUM(SUM({m})) OVER (PARTITION BY region) AS v" + _CG),
    "rank": "SELECT region, city, RANK() OVER (ORDER BY SUM({m}) DESC NULLS LAST) AS v" + _CG,
    "union": (
        "SELECT region, city, COUNT({m}) AS v" + _CG + " UNION ALL SELECT region, city, MAX({m}) AS v"
        + _CG),
}


@pytest.mark.parametrize(
    "inventory", [{}, {"aggregates": [AGGREGATE]}, {"pocket": POCKET}],
    ids=["source", "aggregate", "pocket"],
)
@pytest.mark.parametrize("measure", CALCULATED)
@pytest.mark.parametrize("sql", CALCULATED_SQL.values(), ids=CALCULATED_SQL.keys())
async def test_sql_over_a_calculated_measure_answers_as_postgresql(database, sql, measure, inventory):
    expected = [tuple(row) for row in await database.execute(text(
        sql.format(m=measure, t=CALCULATED[measure])
    ))]
    if " ORDER BY " not in sql.split(" GROUP BY ")[-1]:
        expected.sort(key=str)
    routed, rows = await _answer(database, sql.format(m=measure, t="shop"), **inventory)
    assert expected and rows == expected, routed.rewritten_query


@pytest.mark.parametrize("function", ["STDDEV", "SUM(DISTINCT", "COUNT"])
@pytest.mark.parametrize("measure", ["squares", "margin"])
async def test_a_function_over_a_calculated_measure_without_grouping_is_one_row(
    database, function, measure,
):
    call = f"{function} {{}})" if "(" in function else f"{function}({{}})"
    relation = CALCULATED["squares"] if measure == "squares" else (
        "(SELECT SUM(amount) - COUNT(DISTINCT customer) AS margin FROM shop_fact) shop")
    expected = [tuple(row) for row in await database.execute(text(
        f"SELECT {call.format(measure)} AS v FROM {relation}"
    ))]
    _routed, rows = await _answer(database, f"SELECT {call.format(measure)} AS v FROM shop")
    assert rows == expected and len(rows) == 1


@pytest.mark.parametrize("read", [
    'SUM("__calc_input_buyers")', 'MIN(shop."__calc_input_total")', "MAX(CAST(shop AS TEXT))", "COUNT(shop.*)",
    # PostgreSQL reads table.function as a call over the whole row.
    "MAX(shop.hash_record)", "MAX(nosuch)",
])
@pytest.mark.parametrize("sql", [
    "SELECT region, SUM(margin * 2) AS v FROM shop GROUP BY region ORDER BY {}",
    "SELECT region, SUM(margin * 2) AS v FROM shop GROUP BY region HAVING {} IS NOT NULL",
    "SELECT q.v FROM (SELECT region, SUM(margin * 2) AS v FROM shop GROUP BY region ORDER BY {}) q",
])
async def test_the_inputs_of_a_calculated_measure_cannot_be_read(sql, read):
    """A caller may see the measure and not the measures it is made of."""
    with pytest.raises((SemanticBindingError, UnsupportedSQL)):
        await shop._route(sql.format(read))


async def test_a_natural_join_does_not_compare_the_inputs_of_a_calculated_measure():
    with pytest.raises(UnsupportedSQL, match="NATURAL JOIN"):
        await shop._route(
            "SELECT a.region, SUM(a.margin * 2) AS v FROM shop a NATURAL JOIN shop b GROUP BY a.region")


@pytest.mark.parametrize(("sql", "message"), [
    # One value per group beside one value per row: no single set of rows.
    ("SELECT region, SUM(CASE WHEN city = 'Paris' THEN margin END) AS v FROM shop GROUP BY region",
     "cannot be combined inside one function with 'city'"),
    ("SELECT region, COUNT(*) FILTER (WHERE margin > 9) AS v FROM shop GROUP BY region",
     "only in the condition of an aggregate"),
    ("SELECT q.margin FROM (SELECT region, margin FROM shop) q", "is a calculated measure"),
    ("SELECT q.v FROM (SELECT region, SUM(total) AS v FROM shop WHERE squares > 9 GROUP BY region) q",
     "is a calculated measure"),
])
async def test_a_calculated_measure_with_no_defined_reading_is_refused(sql, message):
    with pytest.raises(UnsupportedSQL, match=re.escape(message)):
        await shop._route(sql)


@pytest.mark.parametrize(("window", "serves"), [
    ("sale_date BETWEEN '2025-02-01' AND '2025-02-28'", True),
    ("sale_date >= '2025-01-01' AND sale_date < '2025-03-01'", True),
    ("sale_date BETWEEN '2025-02-01' AND '2025-02-27'", False),
])
async def test_a_monthly_aggregate_gives_the_answer_of_a_whole_month_window(
    database, monkeypatch, window, serves,
):
    """The aggregate holds the declared month key and no date (Bug-19680)."""
    calendars = copy.deepcopy(shop._HIERARCHIES)
    calendars[0]["levels"][1]["key_encoding"] = "year_month_text_dash"
    monkeypatch.setattr(shop, "_HIERARCHIES", calendars)
    monthly = make_aggregate(
        ["region", "sale_month"], [make_agg_col(BY_NAME["total"], "sum")],
        agg_id="agg-month", physical_table_name="agg_month", target_schema="main",
    )
    held = [*monthly.grain, *(column.physical_col_name for column in monthly.columns)]
    monkeypatch.setattr(shop, "_catalogue", lambda statement, params: (
        held if "information_schema.columns" in statement else [1]
    ))
    await database.execute(text(
        'CREATE TABLE agg_month AS SELECT region, sale_month, SUM(amount) AS "total__sum" '
        "FROM shop_fact GROUP BY region, sale_month"
    ))
    sql = f"SELECT region, SUM(total) AS v FROM shop WHERE {window} GROUP BY region"
    source, expected = await _answer(database, sql)
    assert source.route_type == "source"
    routed, rows = await _answer(database, sql, aggregates=[monthly])
    assert routed.route_type == ("aggregate" if serves else "source"), routed.reason
    assert rows == expected, routed.rewritten_query
    assert bool(expected) is serves


# Bug-19474: whether a question is allowed does not depend on the route.
_BARE = "written without an aggregate"
REFUSED_ROW_FILTERS = {
    "measure without a function, grouped": (
        "SELECT region, total FROM shop WHERE total > 9 GROUP BY region", _BARE),
    "measure without a function in HAVING": (
        "SELECT region, SUM(total) AS v FROM shop WHERE total > 9 GROUP BY region "
        "HAVING total > 1", _BARE),
    "balance, grouped": (
        "SELECT region, SUM(closing) AS v FROM shop WHERE closing > 9 GROUP BY region",
        "semi-additive measure"),
    "calculated, grouped": (
        "SELECT region, SUM(total) AS v FROM shop WHERE squares > 9 GROUP BY region",
        "calculated measure"),
    "balance": (
        "SELECT SUM(closing) AS v FROM shop WHERE closing > 9", "semi-additive measure"),
    "count, grouped": (
        "SELECT region, COUNT(orders) AS v FROM shop WHERE orders > 9 GROUP BY region",
        "counting measure"),
    "count": ("SELECT COUNT(orders) AS v FROM shop WHERE orders > 9", "counting measure"),
    # Bug-19479: the same reasons when the measure is inside a calculation.
    "balance in arithmetic": (
        "SELECT region, SUM(total) AS v FROM shop WHERE closing + 1 > 5 GROUP BY region",
        "semi-additive measure"),
    "calculated in arithmetic": (
        "SELECT region, SUM(total) AS v FROM shop WHERE squares + 1 > 5 GROUP BY region",
        "calculated measure"),
    "count in arithmetic": (
        "SELECT region, COUNT(orders) AS v FROM shop WHERE orders + 1 > 5 GROUP BY region",
        "counting measure"),
    "distinct count": (
        "SELECT COUNT(DISTINCT buyers) AS v FROM shop WHERE buyers > 'c1'", "counting measure"),
}


@pytest.mark.parametrize(
    "inventory", [{}, {"aggregates": [AGGREGATE]}, {"pocket": POCKET}],
    ids=["source", "aggregate", "pocket"],
)
@pytest.mark.parametrize(
    ("sql", "message"), REFUSED_ROW_FILTERS.values(), ids=REFUSED_ROW_FILTERS.keys(),
)
async def test_a_refused_row_filter_is_refused_on_every_route(sql, message, inventory):
    with pytest.raises((SemanticBindingError, UnsupportedSQL), match=message):
        await shop._route(sql, **inventory)
