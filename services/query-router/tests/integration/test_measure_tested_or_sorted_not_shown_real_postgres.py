"""A measure a report tests or sorts by without showing it: known answers on PostgreSQL.

Rule (Bug-11095): a measure named bare in a grouped-value condition (``HAVING``)
or in the sort of a grouped statement means the measure's value for the group,
aggregated by its own aggregation, whether or not the measure is a column of
the answer. A measure named inside a written aggregate (``HAVING AVG(m)``) is
read from the measure's own column, whatever the measure is called.

Every query goes through the product's own parse -> bind -> source SQL path
and is EXECUTED on PostgreSQL. Every expectation is computed separately from
the rows a plain SQL statement reads from the source table.

Requires ``TESSALLITE_VERSIONING_DB_URL`` (``scripts/run-like-ci.sh
query-router`` provides it).

Test escape: the tests of a sort or a condition on a measure used a measure
named like its column, or selected it, so the unselected name either reached
the source unchanged or became an ungrouped physical column.
Guard: this file. Tier: T3 (wrong rows, wrong order).
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from period_members_fixture import compile_source_sql
from period_members_oracle import FLAG as _FLAG
from period_members_oracle import source  # noqa: F401  (fixture)
from src.ir.logical_query import SemanticBindingError
from src.rewrite.source_sql import rewrite_for_source

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _by_year(source):
    """{y: (sum of amount, average amount, distinct customers)} from the rows."""
    groups: dict = {}
    for row in source.rows:
        groups.setdefault(row["y"], []).append(row)
    return {
        y: (
            sum(r["amount"] for r in rows),
            Decimal(sum(r["amount"] for r in rows)) / len(rows),
            len({r["cust"] for r in rows}),
        )
        for y, rows in groups.items()
    }


async def _answer(source, sql):
    rows = await source.run(await compile_source_sql(sql, source.schema))
    return [{k: v for k, v in row.items() if not k.startswith(_FLAG)} for row in rows]


async def _governed_sql(source, sql):
    _, bound, db = await compile_source_sql(sql, source.schema, with_bound=True)
    return await rewrite_for_source(bound, db, target_dialect="postgres")


@pytest.mark.parametrize("aggregation", ["SUM", "AVG"])
@pytest.mark.parametrize("alias", ["cust", "total"])
async def test_written_sort_aggregate_reads_input_despite_the_selected_alias(source, aggregation, alias):
    """Bug-11276: an output label must not replace a written aggregate's input.
    cust exists physically and ranks other years; total is output-only.
    """
    years = _by_year(source)
    statistic = 0 if aggregation == "SUM" else 1
    expected = max(years, key=lambda y: years[y][statistic])
    rows = await _answer(
        source, f'SELECT y, {aggregation}(sales) AS "{alias}" FROM shop '
        f'GROUP BY y ORDER BY {aggregation}(sales) DESC LIMIT 1',
    )
    assert rows == [{"y": expected, alias: years[expected][statistic]}]


async def test_standalone_output_alias_still_sorts_the_selected_value(source):
    years = _by_year(source)
    expected = max(years, key=lambda y: years[y][0])
    rows = await _answer(
        source, 'SELECT y, SUM(sales) AS total FROM shop GROUP BY y ORDER BY total DESC LIMIT 1',
    )
    assert rows == [{"y": expected, "total": years[expected][0]}]


@pytest.mark.parametrize("direction", ["ASC", "DESC"])
async def test_bare_sort_reads_the_output_alias_named_like_another_shown_measure(source, direction):
    """Bug-11323: the sort name is the statement's own output column, not the other measure."""
    years = _by_year(source)
    pick = min if direction == "ASC" else max
    expected = pick(years, key=lambda y: years[y][0])
    rows = await _answer(
        source, "SELECT y, SUM(sales) AS customers, customers AS shown FROM shop "
        f"GROUP BY y ORDER BY customers {direction} LIMIT 1",
    )
    assert rows == [{"y": expected, "customers": years[expected][0], "shown": years[expected][2]}]
    # The two readings must disagree in one direction at least, or this proves nothing.
    assert any(f(years, key=lambda y: years[y][0]) != f(years, key=lambda y: years[y][2]) for f in (min, max))


async def test_bare_sort_finds_the_output_alias_whatever_its_letter_case(source):
    """The parser matches names without regard to case; so does the sort."""
    years = _by_year(source)
    expected = min(years, key=lambda y: years[y][0])
    rows = await _answer(
        source, "SELECT y, SUM(sales) AS Customers, customers AS shown FROM shop "
        "GROUP BY y ORDER BY customers ASC LIMIT 1",
    )
    assert [row["y"] for row in rows] == [expected]


@pytest.mark.parametrize("direction", ["ASC", "DESC"])
async def test_bare_sort_is_not_captured_by_a_quoted_output_name_of_another_case(source, direction):
    """As PostgreSQL reads names: bare y and quoted "Y" are different names, so
    the sort reads the year, not the customer count shown as "Y"."""
    years = _by_year(source)
    pick = min if direction == "ASC" else max
    rows = await _answer(
        source, 'SELECT y AS year, customers AS "Y" FROM shop '
        f"GROUP BY 1 ORDER BY y {direction} LIMIT 1",
    )
    assert [row["year"] for row in rows] == [pick(years)]
    # Sorting by the count must pick another year in one direction at least.
    assert any(f(years) != f(years, key=lambda y: years[y][2]) for f in (min, max))


@pytest.mark.parametrize("select, position, by", [
    ("y AS x, SUM(sales) AS y", 1, "year"),
    ("y AS x, SUM(sales) AS y", 2, "sales"),
    ("y, customers AS c, SUM(sales) AS customers", 2, "customers"),
])
async def test_a_sort_position_names_its_own_item_not_another_items_output_name(source, select, position, by):
    years = _by_year(source)
    rank = {"year": lambda y: y, "sales": lambda y: years[y][0], "customers": lambda y: (years[y][2], y)}[by]
    expected = max(years, key=rank)
    tie = ", 1 DESC" if by == "customers" else ""
    sql = await _governed_sql(source, f"SELECT {select} FROM shop GROUP BY 1 ORDER BY {position} DESC{tie} LIMIT 1")
    assert [int(next(iter(row.values()))) for row in await source.run(sql)] == [expected]


@pytest.mark.parametrize("sort", ["COALESCE(y, 0) DESC", "COALESCE(shop.y, 0) DESC", "y DESC"])
async def test_input_dimension_and_output_alias_keep_their_ordering_scope(source, sort):
    """Bug-11260: expressions read input y; a bare sort reads output y."""
    years = _by_year(source)
    expected = max(years) if sort != "y DESC" else min(years, key=lambda y: years[y][0])
    sql = await _governed_sql(
        source, "SELECT y AS year, -SUM(sales) AS y FROM shop GROUP BY 1 "
        f"ORDER BY {sort} LIMIT 1",
    )
    assert await source.run(sql) == [{"year": expected, "y": -years[expected][0]}]


async def test_grouping_alias_with_competing_definitions_is_refused(source):
    """Bug-11262: never choose the first definition of an ambiguous alias."""
    with pytest.raises(SemanticBindingError, match="ambiguous"):
        await _governed_sql(
            source, "SELECT UPPER(region) AS r, 'X' AS r, SUM(sales) AS s "
            "FROM shop GROUP BY r",
        )


@pytest.mark.parametrize("repeated", [False, True])
async def test_grouping_by_a_scalar_output_alias_executes_its_expression(source, repeated, monkeypatch):
    """Bug-11262: the ambiguity guard preserves ordinary and identical aliases."""
    from sqlglot import Dialect

    projection = "UPPER(region) AS r, " * (2 if repeated else 1)
    statement = f"SELECT {projection}SUM(sales) AS s FROM shop GROUP BY r"
    parser_type = type(Dialect.get_or_raise("postgres").parser())
    parse = parser_type.parse
    authored_parses = 0

    def count_authored_parses(self, tokens, sql=None):
        nonlocal authored_parses
        if sql == statement:
            authored_parses += 1
        return parse(self, tokens, sql=sql)

    monkeypatch.setattr(parser_type, "parse", count_authored_parses)
    sql = await _governed_sql(source, statement)
    assert authored_parses == 1
    columns, rows = await source.run_positional(sql)
    expected = {}
    for row in source.rows:
        key = row["region"].upper()
        expected[key] = expected.get(key, 0) + row["amount"]
    assert columns == ["r"] * (2 if repeated else 1) + ["s"]
    assert sorted(rows) == sorted(
        tuple([region] * (2 if repeated else 1) + [total])
        for region, total in expected.items()
    )


async def test_unshown_period_ranking_preserves_repeated_projection_labels(source):
    """Bug-11263: both x columns survive; private ranking fields stay private."""
    expected_rows = await _answer(
        source, "SELECT y, sales_prior_year FROM shop GROUP BY y "
        "ORDER BY COALESCE(sales_prior_year, 0) DESC, y",
    )
    sql = await _governed_sql(
        source, "SELECT y AS x, 42 AS x FROM shop GROUP BY y "
        "ORDER BY COALESCE(sales_prior_year, 0) DESC, y",
    )
    columns, rows = await source.run_positional(sql)
    public_positions = [i for i, name in enumerate(columns) if not name.startswith("_period_")]
    assert [columns[i] for i in public_positions] == ["x", "x"]
    assert [tuple(row[i] for i in public_positions) for row in rows] == [
        (row["y"], 42) for row in expected_rows
    ]


def _middle(values):
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


async def test_a_condition_on_a_measure_that_is_not_shown(source):
    years = _by_year(source)
    limit = int(_middle([avg for _, avg, _ in years.values()]))
    passing = {y: total for y, (total, avg, _) in years.items() if avg > limit}
    assert 0 < len(passing) < len(years)

    rows = await _answer(
        source, f"SELECT y, sales FROM shop GROUP BY y HAVING avg_sales > {limit}",
    )
    assert all(set(row) == {"y", "sales"} for row in rows)
    assert {r["y"]: r["sales"] for r in rows} == passing


@pytest.mark.parametrize("projection,predicate", [
    ("sales", "AVG(avg_sales)"),
    ("sales", "AVG(s.AVG_SALES)"),
    ("AVG(avg_sales) AS total", "total"),
    ("AVG(avg_sales) AS total, AVG(avg_sales) AS TOTAL", "total"),
])
async def test_a_written_aggregate_reads_the_measure_column_whatever_its_name(
    source, projection, predicate,
):
    years = _by_year(source)
    limit = int(_middle([avg for _, avg, _ in years.values()]))
    rows = await _answer(
        source, f"SELECT y, {projection} FROM shop s GROUP BY y "
        f"HAVING {predicate} > {limit}",
    )
    assert {r["y"] for r in rows} == {y for y, (_, avg, _) in years.items() if avg > limit}


async def test_function_grouping_keeps_the_bound_input_of_a_having_aggregate(source):
    years = _by_year(source)
    limit = int(_middle([avg for _, avg, _ in years.values()]))
    rows = await source.run(await _governed_sql(
        source, "SELECT DATE_TRUNC('year', d) AS period, SUM(sales) AS total FROM shop "
        f"GROUP BY DATE_TRUNC('year', d) HAVING AVG(avg_sales) > {limit}",
    ))
    assert {row["period"].year: row["total"] for row in rows} == {
        year: total for year, (total, avg, _) in years.items() if avg > limit
    }


async def test_a_condition_on_a_shown_measure_tests_its_grouped_value(source):
    years = _by_year(source)
    limit = _middle([total for total, _, _ in years.values()])
    rows = await _answer(
        source, f"SELECT y, sales FROM shop GROUP BY y HAVING sales > {limit}",
    )
    assert {r["y"]: r["sales"] for r in rows} == {
        y: total for y, (total, _, _) in years.items() if total > limit
    }


@pytest.mark.parametrize("nulls", ["", " NULLS LAST"])
async def test_a_sort_on_a_measure_that_is_not_shown(source, nulls):
    years = _by_year(source)
    expected = sorted(years, key=lambda y: (-years[y][2], y))[:3]
    rows = await _answer(
        source,
        f"SELECT y, sales FROM shop GROUP BY y ORDER BY customers DESC{nulls}, y LIMIT 3",
    )
    assert [r["y"] for r in rows] == expected
    assert all(set(row) == {"y", "sales"} for row in rows)
    assert [r["sales"] for r in rows] == [years[y][0] for y in expected]


async def test_a_sort_on_an_average_that_is_not_shown(source):
    years = _by_year(source)
    expected = sorted(years, key=lambda y: -years[y][1])[:2]
    rows = await _answer(
        source, "SELECT y, sales FROM shop GROUP BY y ORDER BY avg_sales DESC LIMIT 2",
    )
    assert [r["y"] for r in rows] == expected


@pytest.mark.parametrize("sort", [
    "COALESCE(sales, 0) DESC",
    "COALESCE(avg_sales, 0) DESC",
    "-sales",
    "avg_sales * 2 DESC",
])
async def test_a_sort_calculation_over_a_shown_measure(source, sort):
    """Bug-11184: inside a sort calculation a returned measure is its returned
    value, not the source column of the same name (which is ungrouped)."""
    years = _by_year(source)
    key = {
        "COALESCE(sales, 0) DESC": lambda y: -years[y][0],
        "COALESCE(avg_sales, 0) DESC": lambda y: -years[y][1],
        "-sales": lambda y: -years[y][0],
        "avg_sales * 2 DESC": lambda y: -years[y][1],
    }[sort]
    rows = await _answer(
        source, f"SELECT y, sales, avg_sales FROM shop GROUP BY y ORDER BY {sort} LIMIT 3",
    )
    assert [r["y"] for r in rows] == sorted(years, key=key)[:3]


async def test_a_sort_calculation_over_a_shown_time_comparison(source):
    """Bug-11183 / Bug-11184: the XMLA Top N sorts by ``COALESCE(m, 0)``. Over a
    time comparison (calculated outside the persona query) the sort reads the
    returned value; with positive amounts it ranks like NULLS LAST."""
    zero = await _answer(
        source,
        "SELECT y, sales_prior_year FROM shop GROUP BY y "
        "ORDER BY COALESCE(sales_prior_year, 0) DESC, y LIMIT 3",
    )
    last = await _answer(
        source,
        "SELECT y, sales_prior_year FROM shop GROUP BY y "
        "ORDER BY sales_prior_year DESC NULLS LAST, y LIMIT 3",
    )
    assert zero == last and zero[0]["sales_prior_year"] is not None


async def test_a_condition_on_an_unshown_balance_tests_its_closing_value(source, monkeypatch):
    """Bug-11215 (GR2-01), Bug-11977: a semi-additive balance named only in
    HAVING is its closing value per group, never its values added across
    dates. The threshold lies between 2020's closing balance and its summed
    amount, so a summed reading would keep 2020."""
    import types as _types

    import period_members_fixture as _fixture

    balance = _types.SimpleNamespace(**{
        **_fixture.MEASURES[0].__dict__,
        "id": "m-balance", "name": "balance",
        "semi_additive_behavior": "last_non_empty",
    })
    monkeypatch.setattr(_fixture, "MEASURES", [*_fixture.MEASURES, balance])
    shown = await _answer(source, "SELECT y, sales, balance FROM shop GROUP BY y ORDER BY y")
    first = shown[0]
    assert first["balance"] < 800 < first["sales"]
    tested = await _answer(
        source, "SELECT y, sales FROM shop GROUP BY y HAVING balance > 800 ORDER BY y",
    )
    assert [row["y"] for row in tested] == [
        row["y"] for row in shown if row["balance"] > 800
    ]
    assert first["y"] not in [row["y"] for row in tested]


async def test_a_legacy_balance_without_a_behaviour_refuses_its_defined_total(source, monkeypatch):
    """Bug-14112: a legacy balance token cannot turn a defined total into a sum."""
    from types import SimpleNamespace

    import period_members_fixture as fixture

    balance = SimpleNamespace(**{
        **fixture.MEASURES[0].__dict__,
        "id": "m-balance", "name": "balance",
        "default_agg": "last_non_empty", "semi_additive_behavior": None,
    })
    monkeypatch.setattr(fixture, "MEASURES", [*fixture.MEASURES, balance])
    with pytest.raises(SemanticBindingError, match="balance aggregation.*without a semi-additive behaviour"):
        await _answer(source, "SELECT balance FROM shop GROUP BY ()")

    # An explicit statistic still applies to the measure's source column.
    expected = sum(row["amount"] for row in source.rows)
    assert await _answer(source, "SELECT SUM(balance) AS amounts FROM shop") == [{"amounts": expected}]


@pytest.mark.parametrize("sort", ["COALESCE(balance, 0)", "balance * 1.0"])
async def test_sort_expression_reads_the_selected_balance_despite_its_output_alias(source, monkeypatch, sort):
    """Bug-11933: a selected balance keeps its value inside the sorting formula."""
    import types as _types
    import period_members_fixture as _fixture

    balance = _types.SimpleNamespace(**{
        **_fixture.MEASURES[0].__dict__, "id": "m-balance", "name": "balance",
        "semi_additive_behavior": "last_non_empty",
    })
    monkeypatch.setattr(_fixture, "MEASURES", [*_fixture.MEASURES, balance])
    latest = {year: max(row["d"] for row in source.rows if row["y"] == year)
              for year in {row["y"] for row in source.rows}}
    closing = {year: sum(row["amount"] for row in source.rows
                         if row["y"] == year and row["d"] == day)
               for year, day in latest.items()}
    expected = max(closing, key=closing.get)
    rows = await _answer(source, "SELECT y, balance AS ranked FROM shop GROUP BY y "
                          f"ORDER BY {sort} DESC LIMIT 1")
    assert rows == [{"y": expected, "ranked": closing[expected]}]


async def test_a_sort_calculation_over_an_unshown_value_on_a_period_answer(source):
    """Bug-11220 (GR2-06): the hidden ranking column survives to the relation
    that sorts and limits; the client reads only the public columns. Oracle:
    years ranked by their SUM(sales) from the source rows."""
    years = _by_year(source)
    expected = sorted(years, key=lambda y: (-years[y][0], y))[:1]
    rows = await _answer(
        source,
        "SELECT y, sales_prior_year FROM shop GROUP BY y "
        "ORDER BY COALESCE(SUM(sales), 0) DESC LIMIT 1",
    )
    assert [r["y"] for r in rows] == expected
    assert rows[0]["sales_prior_year"] is not None


async def test_an_unaliased_literal_survives_a_period_sort_wrapper(source):
    """Bug-11250 (MO3 F4): the period-sort wrapper must not guess a database
    label for an output that has none. ``42`` has no published column name;
    quoting its SQL text fabricated ``"42"`` and the wrapper failed with a
    missing-column error. Oracle: the Top 1 year by SUM of the PRIOR-year
    measure's own value from the source rows."""
    # The prior-year value of the measure for each shown year y is the sum of
    # sales in year y-1 (the fixture's sales_prior_year variant). The sort is a
    # WRITTEN aggregate over the period variant — the ranking column is hidden,
    # which is what engages the wrapper's public-surface reconstruction.
    years = _by_year(source)
    expected = sorted(years, key=lambda y: (-years.get(y - 1, (0, 0, 0))[0], y))[:1]
    rows = await _answer(
        source,
        "SELECT y, 42, sales_prior_year FROM shop GROUP BY y "
        "ORDER BY COALESCE(SUM(sales_prior_year), 0) DESC LIMIT 1",
    )
    assert len(rows) == 1
    assert [r["y"] for r in rows] == expected
    # The literal rode the projection as a literal, not a quoted name.
    assert 42 in rows[0].values()
