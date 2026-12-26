"""A time comparison a report tests or sorts by without showing it: known answers on PostgreSQL.

Rule: a time comparison is used like any other measure. A report may filter on
its grouped value (``HAVING``, a structured measure filter) or sort and rank by
it (``ORDER BY``, with or without a row limit) whether or not the measure is a
column of the answer. It is then calculated exactly as when it is shown: the
same operation on hierarchy members over the persona model query. With no
period of its date on the report it has no value, and the statement is refused
with the message a shown one gets.

Every query goes through the product's own parse -> bind -> source SQL path
and is EXECUTED on PostgreSQL. Every expectation is computed separately, in
``Oracle``, from the rows a plain SQL statement reads from the source tables.

Requires ``TESSALLITE_VERSIONING_DB_URL`` (``scripts/run-like-ci.sh
query-router`` provides it).

Test escape: every test of a filter or a sort on a time comparison also
selected the measure, and the statement's unselected names were resolved to a
physical column, so the condition was applied to the base measure's rows.
Guard: this file. Tier: T3 (wrong rows, wrong order).
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from label_ids import label_id
from period_members_fixture import KINDS, compile_source_sql, persona
from period_members_oracle import CAL as _CAL
from period_members_oracle import FLAG as _FLAG
from period_members_oracle import Oracle as _Oracle
from period_members_oracle import source  # noqa: F401  (fixture)
from src.ir.logical_query import MeasureUndefinedAtGrainError, SemanticBindingError, UnsupportedSQL
from src.rewrite.period_operations import (
    CORRESPONDENCE_PREFIX, MIXED_MEMBERS_PREFIX, SELECTION_PREFIX,
)

_PRIVATE = (MIXED_MEMBERS_PREFIX, SELECTION_PREFIX, CORRESPONDENCE_PREFIX)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_SHOWN = ("y", "m")
_KINDS = ["prior_year", "ytd", "lag", "trailing_n", "yoy_growth"]


def _expected(source, kind, slice_fields=(), **statistic):
    """{(slice..., y, m): the comparison's value}, from the source rows."""
    oracle = _Oracle(source.rows, _CAL[:3], slice_fields)
    cells = {}
    for (slice_, member), value in oracle.expected(kind, KINDS.get(kind), **statistic).items():
        row = dict(zip([f for f, _ in _CAL], member))
        cells[tuple(slice_) + tuple(row[f] for f in _SHOWN)] = value
    return cells


def _base(source, slice_fields=()):
    totals = {}
    for row in source.rows:
        key = tuple(row[f] for f in slice_fields) + tuple(row[f] for f in _SHOWN)
        totals[key] = totals.get(key, 0) + row["amount"]
    return totals


def _threshold(values):
    """A value that splits the cells: some above, some below, some empty."""
    known = sorted(v for v in values if v is not None)
    assert len(known) > 3
    middle = known[len(known) // 2]
    assert middle == int(middle)  # amounts are whole numbers
    return int(middle)


async def _answer(source, sql, **kwargs):
    rows = await source.run(await compile_source_sql(sql, source.schema, **kwargs))
    assert all(row[c] == 1 for row in rows for c in row if c.startswith(_FLAG))
    # The execute path removes every private period column before it answers.
    return [{k: v for k, v in row.items() if not k.startswith(_PRIVATE)} for row in rows]


@pytest.mark.parametrize("kind", _KINDS)
async def test_a_grouped_value_condition_on_a_comparison_that_is_not_shown(source, kind):
    """HAVING on the measure, and the same condition sent as a structured
    measure filter: the rows are those whose comparison passes, and the
    measure is not a column of the answer."""
    expected, base = _expected(source, kind), _base(source)
    limit = _threshold(expected.values())
    passing = {cell: base[cell] for cell, value in expected.items()
               if value is not None and value > limit}
    assert 0 < len(passing) < len(expected)

    having = await _answer(
        source,
        f"SELECT y, m, sales FROM shop GROUP BY y, m HAVING SUM(sales_{kind}) > {limit}",
    )
    structured = await _answer(
        source, "SELECT y, m, sales FROM shop GROUP BY y, m",
        measure_filters=[(f"sales_{kind}", "gt", limit)],
    )
    for answer in (having, structured):
        assert all(set(row) == {"y", "m", "sales"} for row in answer)
        assert {(r["y"], r["m"]): r["sales"] for r in answer} == passing


@pytest.mark.parametrize(("columns", "names"), [
    ("y, m", {"y", "m"}),                                       # the members only
    ("y, m, COUNT(*) AS n", {"y", "m", "n"}),                   # a row count
    ("y, m, SUM(sales) - SUM(avg_sales) AS d", {"y", "m", "d"}),  # a calculation
    ("y, m, ROUND(SUM(sales), 0) AS r", {"y", "m", "r"}),
])
async def test_the_condition_does_not_depend_on_what_else_the_report_shows(source, columns, names):
    expected = _expected(source, "prior_year")
    limit = _threshold(expected.values())
    passing = {cell for cell, value in expected.items() if value is not None and value > limit}
    rows = await _answer(
        source,
        f"SELECT {columns} FROM shop GROUP BY y, m HAVING SUM(sales_prior_year) > {limit}",
    )
    assert {(r["y"], r["m"]) for r in rows} == passing
    assert all(set(row) == names for row in rows)


async def test_the_condition_gives_the_same_rows_whether_the_comparison_is_shown(source):
    limit = _threshold(_expected(source, "prior_year").values())
    hidden = await _answer(
        source,
        f"SELECT y, m, sales FROM shop GROUP BY y, m HAVING SUM(sales_prior_year) > {limit}",
    )
    shown = await _answer(
        source,
        "SELECT y, m, sales, sales_prior_year FROM shop GROUP BY y, m "
        f"HAVING SUM(sales_prior_year) > {limit}",
    )
    key = lambda row: (row["y"], row["m"])  # noqa: E731
    assert sorted(map(key, hidden)) == sorted(map(key, shown)) and hidden
    assert all(row["sales_prior_year"] > limit for row in shown)


async def test_a_condition_on_an_empty_comparison_keeps_or_drops_the_empty_cells(source):
    expected = _expected(source, "prior_year")
    empty = {cell for cell, value in expected.items() if value is None}
    assert empty and len(empty) < len(expected)
    rows = await _answer(
        source,
        "SELECT y, m, sales FROM shop GROUP BY y, m HAVING SUM(sales_prior_year) IS NULL",
    )
    assert {(r["y"], r["m"]) for r in rows} == empty


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize("order", ["sales_{k}", "SUM(sales_{k})"])
async def test_a_sort_and_a_rank_by_a_comparison_that_is_not_shown(source, kind, order):
    """ORDER BY the measure, bare or aggregated, with and without a row limit.
    PostgreSQL sorts empty values last when ascending; amounts are distinct,
    so the order of the cells that have a value is exact."""
    expected = _expected(source, kind)
    ranked = sorted((value, cell) for cell, value in expected.items() if value is not None)
    assert len({value for value, _ in ranked}) == len(ranked) > 3
    by = order.format(k=kind)

    rows = await _answer(
        source, f"SELECT y, m, sales FROM shop GROUP BY y, m ORDER BY {by} ASC",
    )
    assert all(set(row) == {"y", "m", "sales"} for row in rows)
    assert len(rows) == len(expected)
    assert [(r["y"], r["m"]) for r in rows[: len(ranked)]] == [cell for _, cell in ranked]

    bottom = await _answer(
        source, f"SELECT y, m, sales FROM shop GROUP BY y, m ORDER BY {by} ASC LIMIT 3",
    )
    assert [(r["y"], r["m"]) for r in bottom] == [cell for _, cell in ranked[:3]]

    top = await _answer(
        source,
        f"SELECT y, m, sales FROM shop GROUP BY y, m "
        f"HAVING SUM(sales_{kind}) IS NOT NULL ORDER BY {by} DESC LIMIT 3",
    )
    assert [(r["y"], r["m"]) for r in top] == [cell for _, cell in ranked[::-1][:3]]

    empty_last = await _answer(
        source,
        f"SELECT y, m, sales FROM shop GROUP BY y, m ORDER BY {by} DESC NULLS LAST LIMIT 3",
    )
    assert [(r["y"], r["m"]) for r in empty_last] == [cell for _, cell in ranked[::-1][:3]]


@pytest.mark.parametrize("shown", ["", ", sales_prior_year"])
async def test_a_statistic_asked_in_the_condition_or_the_sort_is_that_statistic(source, shown):
    """HAVING MAX(m) and ORDER BY MAX(m) ask for the largest row of the
    comparison's period, as SELECT MAX(m) does; not for the measure's default
    total. The largest row of a month is far below the month's total, so a
    condition applied to the total keeps other rows."""
    largest = _expected(source, "prior_year", value=lambda rows: max(r["amount"] for r in rows))
    totals = _expected(source, "prior_year")
    limit = _threshold(largest.values())
    passing = {cell for cell, value in largest.items() if value is not None and value > limit}
    assert passing and passing != {
        cell for cell, value in totals.items() if value is not None and value > limit
    }
    rows = await _answer(
        source,
        f"SELECT y, m, sales{shown} FROM shop GROUP BY y, m "
        f"HAVING MAX(sales_prior_year) > {limit}",
    )
    assert {(r["y"], r["m"]) for r in rows} == passing

    ranked = sorted((value, cell) for cell, value in largest.items() if value is not None)
    assert len({value for value, _ in ranked}) == len(ranked)
    ordered = await _answer(
        source,
        f"SELECT y, m, sales{shown} FROM shop GROUP BY y, m "
        "ORDER BY MAX(sales_prior_year) ASC LIMIT 4",
    )
    assert [(r["y"], r["m"]) for r in ordered] == [cell for _, cell in ranked[:4]]


_STATISTICS = {
    "AVG": lambda rows: sum(r["amount"] for r in rows) / Decimal(len(rows)),
    "MIN": lambda rows: min(r["amount"] for r in rows),
    "MAX": lambda rows: max(r["amount"] for r in rows),
    "COUNT": lambda rows: len(rows),
}


@pytest.mark.parametrize("kind", ["prior_year", "ytd", "lag"])
@pytest.mark.parametrize("statistic", sorted(_STATISTICS))
async def test_each_statistic_of_each_operation_in_a_condition(source, kind, statistic):
    """The counterpart, the running total and the neighbour, each asked for
    its average, smallest row, largest row and row count in a condition on a
    measure the report does not show.

    The threshold lies between two of the values, never on one: an average is
    a repeating decimal, and a threshold equal to a cell's own average would
    test how its last digit is rounded, not which rows pass."""
    expected = _expected(source, kind, value=_STATISTICS[statistic])
    known = sorted({value for value in expected.values() if value is not None})
    assert len(known) > 2
    middle = len(known) // 2
    limit = (Decimal(known[middle - 1]) + Decimal(known[middle])) / 2
    passing = {cell for cell, value in expected.items() if value is not None and value > limit}
    assert passing
    rows = await _answer(
        source,
        f"SELECT y, m, sales FROM shop GROUP BY y, m "
        f"HAVING {statistic}(sales_{kind}) > {limit}",
    )
    assert {(r["y"], r["m"]) for r in rows} == passing


_ROWS_OF = "(SELECT EXTRACT(YEAR FROM d)::int AS y, EXTRACT(MONTH FROM d)::int AS m, amount, cust FROM {s}.sales)"
_PERIODS = {"prior_year": "f.y = c.y - 1 AND f.m = c.m", "ytd": "f.y = c.y AND f.m <= c.m"}


@pytest.mark.parametrize(("base", "function", "kind"), [
    (base, function, kind)
    for base in ("sales", "double_sales", "net_sales")
    for function in ("COUNT", "COUNT(DISTINCT", "SUM", "AVG", "MAX", "STDDEV", "VAR_POP")
    for kind in sorted(_PERIODS)
    # A running deviation of rows cannot be built from the periods' values: refused.
    if not (kind == "ytd" and base != "net_sales" and function in ("STDDEV", "VAR_POP"))
])
async def test_a_function_over_a_comparison_answers_as_postgresql(source, base, function, kind):
    """The function reads the rows of the comparison's periods, or the one
    value of a measure calculated from finished figures (Bug-19741). COUNT of
    a period without rows is 0, shown, in a condition and in a sort."""
    rows_of = _ROWS_OF.format(s=source.schema)
    cells = f"(SELECT DISTINCT y, m FROM {rows_of} r) c"
    if base == "net_sales":
        relation = (f"(SELECT c.y, c.m, (SELECT SUM(amount) - COUNT(DISTINCT cust) FROM {rows_of} f "
                    f"WHERE {_PERIODS[kind]}) AS v FROM {cells})")
    else:
        value = "f.amount * 2" if base == "double_sales" else "f.amount"
        relation = f"(SELECT c.y, c.m, {value} AS v FROM {cells} LEFT JOIN {rows_of} f ON {_PERIODS[kind]})"
    call = function + (" " if "(" in function else "(")
    expected = {
        (r["y"], r["m"]): r["v"] for r in await source.run(
            f"SELECT y, m, {call}v) AS v FROM {relation} shop GROUP BY y, m")
    }
    asked = f"{call}{base}_{kind})"
    shown = await _answer(source, f"SELECT y, m, {asked} AS v FROM shop GROUP BY y, m")
    assert {(r["y"], r["m"]): r["v"] for r in shown} == expected
    empty = await _answer(source, f"SELECT y, m FROM shop GROUP BY y, m HAVING COALESCE({asked}, 0) = 0")
    assert {(r["y"], r["m"]) for r in empty} == {cell for cell, v in expected.items() if not v}
    ranked = await _answer(source, f"SELECT y, m FROM shop GROUP BY y, m ORDER BY {asked} NULLS FIRST, y, m")
    assert [(r["y"], r["m"]) for r in ranked] == [
        cell for cell, v in sorted(expected.items(), key=lambda i: (i[1] is not None, i[1] or 0, i[0]))
    ]


def _table_of_rows(source, base, kind, by_region):
    """The comparison as a table: for each month (and region, when the report
    has it) the rows of its periods, or one empty row; a figure calculated as
    written has one row."""
    rows_of = _ROWS_OF.format(s=source.schema).replace("cust FROM", "cust, region FROM")
    cells = f"(SELECT DISTINCT y, m{', region' if by_region else ''} FROM {rows_of} r) c"
    on = _PERIODS[kind] + (" AND f.region = c.region" if by_region else "")
    region = "c.region" if by_region else "f.region"
    if base == "net_sales":
        return (f"(SELECT c.y, c.m, c.region, (SELECT SUM(amount) - COUNT(DISTINCT cust) "
                f"FROM {rows_of} f WHERE {on}) AS {base}_{kind} FROM {cells})")
    value = "f.amount * 2" if base == "double_sales" else "f.amount"
    return (f"(SELECT c.y, c.m, {region}, {value} AS {base}_{kind} "
            f"FROM {cells} LEFT JOIN {rows_of} f ON {on})")


# Each statement is ordinary SQL. ``{v}`` is the comparison.
_ANY_SQL = {
    "window": "SELECT region, y, m, SUM({v}) AS v, LAG(SUM({v})) OVER (PARTITION BY region ORDER BY y, m) AS w "
              "FROM shop GROUP BY region, y, m",
    "running window": "SELECT region, y, m, SUM(SUM({v})) OVER (PARTITION BY region ORDER BY y, m) AS w, "
                      "RANK() OVER (ORDER BY SUM({v}) DESC NULLS LAST) AS r FROM shop GROUP BY region, y, m",
    "named window": "SELECT region, y, m, MAX(SUM({v})) OVER w AS v FROM shop GROUP BY 1, 2, 3 "
                    "WINDOW w AS (PARTITION BY y)",
    "with": "WITH a AS (SELECT region, y, m, SUM({v}) AS v FROM shop GROUP BY region, y, m) "
            "SELECT y, SUM(v) AS v, COUNT(v) AS n FROM a WHERE region = 'EU' GROUP BY y HAVING COUNT(*) > 1",
    "with, the same name": "WITH a AS (SELECT region, y, m, SUM({v}) AS {v} FROM shop GROUP BY region, y, m) "
                           "SELECT region, MAX({v}) AS v FROM a WHERE {v} > 10 GROUP BY region",
    "two reads joined": "WITH a AS (SELECT y, m, SUM({v}) AS v FROM shop GROUP BY y, m), "
                        "b AS (SELECT y, m, MAX({v}) AS v FROM shop GROUP BY y, m) "
                        "SELECT a.y, a.m, a.v - b.v AS d FROM a JOIN b ON a.y = b.y AND a.m = b.m",
    "union": "SELECT region, y, m, SUM({v}) AS v FROM shop WHERE region = 'EU' GROUP BY region, y, m "
             "UNION ALL SELECT 'all', y, m, MAX({v}) FROM shop GROUP BY region, y, m",
    "except": "SELECT y, m FROM shop GROUP BY y, m EXCEPT "
              "SELECT y, m FROM shop GROUP BY y, m HAVING SUM({v}) IS NULL",
    "in a list": "SELECT q.y, q.m FROM (SELECT y, m, SUM({v}) AS v FROM shop GROUP BY y, m) q "
                 "WHERE q.v IN (SELECT MAX({v}) FROM shop GROUP BY y, m)",
    "beside the rows": "SELECT q.y, q.v, r.n FROM (SELECT y, m, SUM({v}) AS v FROM shop GROUP BY y, m) q "
                       "JOIN (SELECT y, COUNT(DISTINCT m) AS n FROM shop GROUP BY y) r ON r.y = q.y",
    "one inside another": "SELECT y, m, SUM({v}) AS v FROM shop GROUP BY y, m HAVING SUM({v}) > "
                          "(SELECT AVG(q.v) FROM (SELECT y, m, SUM({v}) AS v FROM shop GROUP BY y, m) q)",
    "a scalar beside it": "SELECT s.y, s.m, SUM(s.{v}) AS v, (SELECT MAX(q.v) FROM (SELECT y, m, SUM({v}) AS v "
                          "FROM shop GROUP BY y, m) q WHERE q.y = s.y) FROM shop s GROUP BY s.y, s.m",
    "distinct and limit": "WITH a AS (SELECT y, m, SUM({v}) AS v FROM shop GROUP BY y, m "
                          "ORDER BY SUM({v}) DESC NULLS LAST LIMIT 3) SELECT y, m, v FROM a",
    "alias of a field": "WITH a AS (SELECT y AS yr, m AS mo, COALESCE(SUM({v}), 0) / 4 AS v FROM shop s "
                        "GROUP BY yr, mo) SELECT yr, SUM(v) AS v FROM a GROUP BY yr",
    "calculation": "SELECT y, m, SUM({v} * 2 + 1) AS v FROM shop GROUP BY y, m",
    "calculation, no rows": "SELECT y, m, SUM(COALESCE({v}, 0)) AS v, COUNT(COALESCE({v}, 0)) AS n "
                            "FROM shop GROUP BY y, m",
    "case": "SELECT y, m, SUM(CASE WHEN {v} > 9 THEN {v} ELSE 0 END) AS v FROM shop GROUP BY y, m",
    "calculation tested": "SELECT y, m FROM shop GROUP BY y, m "
                          "HAVING SUM(CASE WHEN {v} > 9 THEN {v} ELSE 0 END) > 0",
    "calculation sorted": "SELECT y, m FROM shop GROUP BY y, m ORDER BY SUM({v} * -1) NULLS LAST, y, m LIMIT 5",
    "average": "SELECT y, m, ROUND(AVG({v} / 3), 4) AS v, MIN(ABS({v})) AS w FROM shop GROUP BY y, m",
    "filter on itself": "SELECT y, m, SUM({v}) FILTER (WHERE {v} > 100) AS v, "
                        "COUNT(*) FILTER (WHERE {v} > 100) AS n FROM shop GROUP BY y, m",
}
_OF_ROWS_ONLY = {
    "filter on a field": "SELECT y, m, SUM({v}) FILTER (WHERE region = 'EU') AS v, COUNT({v}) AS n "
                         "FROM shop GROUP BY y, m",
}
_ONE_PERIOD_ONLY = {
    "percentile": "SELECT y, m, PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {v}) AS v FROM shop GROUP BY y, m",
    "percentile of a calculation": "SELECT y, m, PERCENTILE_DISC(0.25) WITHIN GROUP (ORDER BY {v} * 2) AS v "
                                   "FROM shop GROUP BY y, m",
    "percentile, filtered": "SELECT y, m, PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {v}) "
                            "FILTER (WHERE {v} > 100) AS v FROM shop GROUP BY y, m",
    "deviation of a calculation": "SELECT y, m, STDDEV({v} * 2) AS v FROM shop GROUP BY y, m",
}


def _comparable(rows):
    def plain(value):
        return round(float(value), 6) if isinstance(value, (Decimal, float, int)) else value
    return sorted((tuple((k, plain(v)) for k, v in row.items()) for row in rows), key=repr)


def _places(base, kind):
    if base == "net_sales":
        # One value for the report's own group: the table holds it for each
        # region, so the statement groups by region.
        return ["window", "running window", "with", "with, the same name"]
    return [*_ANY_SQL, *_OF_ROWS_ONLY, *(_ONE_PERIOD_ONLY if kind == "prior_year" else ())]


@pytest.mark.parametrize(("base", "kind", "place"), [
    (base, kind, place)
    for base in ("sales", "double_sales", "net_sales") for kind in sorted(_PERIODS)
    for place in _places(base, kind)
])
async def test_a_comparison_is_used_anywhere_as_in_postgresql(source, base, kind, place):
    """Bug-19748: PostgreSQL runs the same statement over a table that holds
    the rows of each comparison's periods; the answers are equal."""
    statement = {**_ANY_SQL, **_OF_ROWS_ONLY, **_ONE_PERIOD_ONLY}[place].format(v=f"{base}_{kind}")
    by_region = "GROUP BY region" in statement or "GROUP BY 1, 2, 3" in statement
    table = _table_of_rows(source, base, kind, by_region)
    expected = await source.run(statement.replace("FROM shop s ", f"FROM {table} s ").replace(
        "FROM shop", f"FROM {table} shop"))
    assert expected
    assert _comparable(await _answer(source, statement)) == _comparable(expected)


@pytest.mark.parametrize("kind", [
    "lag", "lead", "trailing_n", "last_n_periods", "moving_avg_n", "yoy_growth", "yoy_growth_pct",
    "pct_change", "cagr", "prior_quarter", "prior_month", "qtd", "mtd", "ytd_prior_year",
    "same_period_last_year", "period_to_date",
])
async def test_every_kind_keeps_its_value_in_a_nested_statement(source, kind):
    """The value a report shows is the value a WITH query, a window function
    and a calculation inside the function work with."""
    v = f"sales_{kind}"
    flat = {(r["y"], r["m"]): r["v"] for r in await _answer(
        source, f"SELECT y, m, SUM({v}) AS v FROM shop GROUP BY y, m")}
    assert any(value is not None for value in flat.values())
    nested = await _answer(source, (
        f"WITH a AS (SELECT y, m, SUM({v}) AS v, SUM({v} * 2) AS twice, "
        f"COUNT(SUM({v})) OVER () AS known FROM shop GROUP BY y, m) SELECT * FROM a"
    ))
    known = sum(value is not None for value in flat.values())
    assert {(r["y"], r["m"]): r["v"] for r in nested} == flat
    for row in nested:
        assert row["known"] == known
        assert row["twice"] == (None if row["v"] is None else pytest.approx(row["v"] * 2))


async def test_a_period_condition_of_a_nested_read_still_reads_the_earlier_periods(source):
    expected = {cell: value for cell, value in _expected(source, "prior_year").items() if cell[0] == 2022}
    rows = await _answer(source, (
        "WITH a AS (SELECT y, m, SUM(sales_prior_year) AS v FROM shop WHERE y = 2022 GROUP BY y, m) "
        "SELECT y, m, v FROM a"))
    assert any(expected.values())
    assert {(r["y"], r["m"]): r["v"] for r in rows} == expected


@pytest.mark.parametrize(("query", "message"), [
    ("SELECT y, m, SUM(sales - sales_prior_year) AS v FROM shop GROUP BY y, m", "Combine the finished aggregates"),
    ("SELECT y, m, SUM(sales_prior_year) FILTER (WHERE m = 3) AS v FROM shop GROUP BY y, m", "no single meaning"),
    ("SELECT y, LAG(sales_prior_year) OVER (ORDER BY y) AS v FROM shop", "Add GROUP BY"),
    ("SELECT s.y, SUM(s.sales_prior_year) AS v FROM shop s JOIN (SELECT DISTINCT y FROM shop) q ON q.y = s.y "
     "GROUP BY s.y", "in its own subquery"),
    ("WITH a AS (SELECT y, SUM(sales_prior_year) AS v FROM shop WHERE y IN (SELECT MAX(y) FROM shop) GROUP BY y) "
     "SELECT * FROM a", "cannot hold a subquery"),
    ("SELECT y, m, STDDEV(sales_ytd * 2) AS v FROM shop GROUP BY y, m", "cannot be rebuilt"),
    ("SELECT y, m, PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY sales_yoy_growth * 2) AS v FROM shop GROUP BY y, m",
     "one value for each group"),
])
async def test_what_has_no_answer_is_refused_with_the_way_to_ask(source, query, message):
    with pytest.raises((SemanticBindingError, UnsupportedSQL), match=message):
        await compile_source_sql(query, source.schema)


async def test_a_rank_inside_each_region_uses_that_regions_own_comparison(source):
    expected = _expected(source, "prior_year", slice_fields=("region",))
    ranked = sorted(
        ((value, cell) for cell, value in expected.items() if value is not None),
        reverse=True,
    )
    rows = await _answer(
        source,
        "SELECT region, y, m, sales FROM shop GROUP BY region, y, m "
        "HAVING SUM(sales_prior_year) IS NOT NULL ORDER BY sales_prior_year DESC LIMIT 4",
    )
    assert [(r["region"], r["y"], r["m"]) for r in rows] == [cell for _, cell in ranked[:4]]


async def test_a_period_filter_still_reads_the_earlier_periods(source):
    """The year filter is applied after the comparison, as for a shown one."""
    expected = {cell: value for cell, value in _expected(source, "prior_year").items()
                if cell[0] == 2022 and value is not None}
    assert expected
    rows = await _answer(
        source,
        "SELECT y, m, sales FROM shop WHERE y = 2022 GROUP BY y, m "
        "HAVING SUM(sales_prior_year) IS NOT NULL",
    )
    assert {(r["y"], r["m"]) for r in rows} == set(expected)

    # The statement passes the filter audit every answer passes before it runs.

    sql, bound, db = await compile_source_sql(
        "SELECT y, m, sales FROM shop WHERE y = 2022 AND region = 'EU' GROUP BY y, m "
        "HAVING SUM(sales_prior_year) IS NOT NULL",
        source.schema, with_bound=True,
    )
    assert bound.resolved_filters


@pytest.mark.parametrize("query", [
    "SELECT region, sales FROM shop GROUP BY region HAVING SUM(sales_prior_year) > 1",
    "SELECT region, sales FROM shop GROUP BY region ORDER BY sales_prior_year DESC",
    "SELECT region, sales FROM shop GROUP BY region ORDER BY SUM(sales_ytd) DESC LIMIT 1",
])
async def test_without_a_period_on_the_report_the_statement_is_refused(source, query):
    """It only needs a date: with none, the message a shown comparison gets."""
    with pytest.raises(MeasureUndefinedAtGrainError, match="needs a date field on the report") as error:
        await compile_source_sql(query, source.schema)
    assert error.value.cause == MeasureUndefinedAtGrainError.NO_PERIOD
    assert error.value.measures and all(name.startswith("sales_") for name in error.value.measures)


async def test_a_structured_filter_without_a_period_is_refused(source):
    with pytest.raises(MeasureUndefinedAtGrainError, match="needs a date field on the report"):
        await compile_source_sql(
            "SELECT region, sales FROM shop GROUP BY region", source.schema,
            measure_filters=[("sales_prior_year", "gt", 1)],
        )


_EVERY_FIELD = {"d", "region", "y", "q", "m", "day"}


_NESTED = (
    "WITH a AS (SELECT region, y, m, SUM(sales_prior_year) AS v FROM shop GROUP BY region, y, m) "
    "SELECT region, y, m, v, LAG(v) OVER (PARTITION BY region ORDER BY y, m) AS w FROM a"
)


async def test_a_nested_comparison_reads_only_the_rows_of_the_persona(source):
    """A persona's default filter reaches the model query below the caller's SQL."""
    everything = await _answer(source, _NESTED)
    assert _comparable(await _answer(source, _NESTED, persona=persona(_EVERY_FIELD))) == _comparable(everything)
    limited = persona(_EVERY_FIELD)
    limited.default_filters = {str(label_id("d-region")): "EU"}
    rows = await _answer(source, _NESTED, persona=limited)
    assert _comparable(rows) == _comparable([r for r in everything if r["region"] == "EU"]) and rows


async def test_a_nested_comparison_without_its_date_or_field_is_refused(source):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as no_date:
        await compile_source_sql(
            _NESTED, source.schema, persona=persona(_EVERY_FIELD), restricted_columns=[label_id("c-d")])
    with pytest.raises(HTTPException) as no_field:
        await compile_source_sql(
            "SELECT y, m, SUM(sales_prior_year) FILTER (WHERE region = 'EU') AS v FROM shop GROUP BY y, m",
            source.schema, persona=persona(_EVERY_FIELD - {"region"}))
    assert no_date.value.status_code == no_field.value.status_code == 403


async def test_a_persona_with_the_date_gets_the_same_rows(source):
    limit = _threshold(_expected(source, "prior_year").values())
    sql = f"SELECT y, m, sales FROM shop GROUP BY y, m HAVING SUM(sales_prior_year) > {limit}"
    plain = await _answer(source, sql)
    scoped = await _answer(source, sql, persona=persona(_EVERY_FIELD))
    key = lambda row: (row["y"], row["m"])  # noqa: E731
    assert sorted(scoped, key=key) == sorted(plain, key=key) and plain


@pytest.mark.parametrize("clause", [
    "HAVING SUM(sales_prior_year) > 1", "ORDER BY sales_prior_year DESC",
])
async def test_a_list_without_the_date_changes_no_tested_or_sorted_answer(source, clause):
    """A persona's list decides which dimensions it publishes and withholds no
    column (Bug-13076, constitution 1.3a): a comparison in a condition or a
    sort still works from the date, exactly as for a shown comparison."""
    sql = f"SELECT y, m, sales FROM shop GROUP BY y, m {clause}"
    listed = await _answer(source, sql, persona=persona(_EVERY_FIELD - {"d"}))
    plain = await _answer(source, sql)
    key = lambda row: (row["y"], row["m"])  # noqa: E731
    assert sorted(listed, key=key) == sorted(plain, key=key) and plain


@pytest.mark.parametrize("clause", [
    "HAVING SUM(sales_prior_year) > 1", "ORDER BY sales_prior_year DESC",
])
async def test_a_caller_whose_model_lacks_the_date_cannot_test_or_sort_by_it(source, clause):
    """Column security withholds the date column. The levels computed from it
    are not in the caller's scoped model (constitution 1.3a): the statement
    fails at binding as fields that do not exist, exactly as for a shown
    comparison, with no rows and without naming the date."""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as refused:
        await compile_source_sql(
            f"SELECT y, m, sales FROM shop GROUP BY y, m {clause}", source.schema,
            persona=persona(_EVERY_FIELD), restricted_columns=[label_id("c-d")],
        )
    assert refused.value.status_code == 403
    assert refused.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"
    assert "'d'" not in str(refused.value.detail)


@pytest.mark.parametrize("statement", [
    "SELECT y, m, sales, sales_prior_year FROM shop GROUP BY y, m",
    "SELECT y, m, sales FROM shop GROUP BY y, m HAVING SUM(sales_prior_year) > 1",
    "SELECT y, m, sales FROM shop GROUP BY y, m ORDER BY sales_prior_year DESC",
    "SELECT y, m, sales FROM shop GROUP BY y, m ORDER BY SUM(sales_prior_year) DESC",
    "SELECT y, m, SUM(net_sales * 2) AS v FROM shop GROUP BY y, m",
    "SELECT y, m, sales FROM shop GROUP BY y, m HAVING SUM(net_sales * 2) > 1",
    "SELECT MAX(q.v) AS v FROM (SELECT y, SUM(net_sales) AS v FROM shop GROUP BY y) q",
    "WITH a AS (SELECT y, SUM(sales_prior_year) AS v FROM shop GROUP BY y) SELECT v FROM a",
    "SELECT y, SUM(sales) AS v FROM shop GROUP BY y UNION ALL SELECT y, SUM(sales_prior_year) FROM shop GROUP BY y",
    "SELECT y, RANK() OVER (ORDER BY SUM(sales_prior_year)) AS v FROM shop GROUP BY y",
    "SELECT y, m, SUM(sales_prior_year * 2) AS v FROM shop GROUP BY y, m",
])
async def test_a_caller_whose_model_lacks_the_measure_cannot_show_test_or_sort_by_it(source, statement):
    """Through the real persona gate: a measure outside the caller's model is
    refused at binding, in a condition or a sort exactly as in the column
    list. Nothing is calculated for it, so no threshold can probe its value."""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as refused:
        await compile_source_sql(
            statement, source.schema,
            persona=persona(_EVERY_FIELD, without_measures={"sales_prior_year", "net_sales"}),
        )
    assert refused.value.status_code == 403
    assert "sales_prior_year" not in str(refused.value.detail)
