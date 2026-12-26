"""A closing balance used anywhere SQL allows a value: known answers on PostgreSQL.

Rule: the name of a semi-additive measure, alone in a grouped SELECT, is the
finished balance of the group: the total of the last date that has a value.
Inside an aggregate function, or in a SELECT of rows, it is the value of each
row. Both hold in a flat statement, a subquery, a WITH query, a window
function, a set operation and a calculation (Bug-19755).

Every statement goes through the product's own path and is EXECUTED. The
expected rows come from PostgreSQL running the same statement over the source
rows, where ``{c}`` is the balance written out and ``{r}`` the row's value.

Requires ``TESSALLITE_VERSIONING_DB_URL``.

Test escape: closing balances were tested only in flat statements and as a
plain grouped derived table. Guard: this file. Tier: T3 (wrong numbers).
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from label_ids import label_id
from period_members_fixture import compile_source_sql, persona
from period_members_oracle import FLAG
from period_members_oracle import source  # noqa: F401  (fixture)
from src.ir.logical_query import UnsupportedSQL

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_PAIRS = "unnest(ARRAY_AGG(amount), ARRAY_AGG(d))"
_BALANCE = (
    f"(SELECT SUM(p.a) FROM {_PAIRS} p(a, dt) WHERE p.dt = "
    f"(SELECT MAX(z.dt) FROM {_PAIRS} z(a, dt) WHERE z.a IS NOT NULL))"
)
_ROWS = (
    "(SELECT EXTRACT(YEAR FROM d)::int AS y, EXTRACT(MONTH FROM d)::int AS m, d, region, amount, "
    "amount AS sales FROM {s}.sales) shop"
)

_STATEMENTS = {
    "with": "WITH a AS (SELECT region, y, {c} AS v FROM shop GROUP BY region, y) SELECT y, SUM(v) AS v FROM a GROUP BY y",
    "derived table": "SELECT q.y, q.v / 2 AS v FROM (SELECT y, {c} AS v FROM shop GROUP BY y) q WHERE q.v > 1000",
    "window": "SELECT y, {c} AS v, LAG({c}) OVER (ORDER BY y) AS w FROM shop GROUP BY y",
    "window over rows": "SELECT region, y, SUM({r}) OVER (PARTITION BY region) AS v FROM shop",
    "window over totals": "SELECT y, LAG(SUM({r})) OVER (ORDER BY y) AS v FROM shop GROUP BY y",
    "union": "SELECT y, {c} AS v FROM shop GROUP BY y UNION ALL SELECT 0, SUM({r}) FROM shop",
    "in a list": "SELECT q.y FROM (SELECT y, {c} AS v FROM shop GROUP BY y) q "
                 "WHERE q.v NOT IN (SELECT {c} FROM shop GROUP BY region, y)",
    "joined": "SELECT a.y, a.v - b.v AS v FROM (SELECT y, {c} AS v FROM shop GROUP BY y) a "
              "JOIN (SELECT y, MAX({r}) AS v FROM shop GROUP BY y) b ON a.y = b.y",
    "calculation on the balance": "SELECT y, {c} * 2 AS v, COALESCE({c}, 0) - SUM(sales) AS w FROM shop GROUP BY y",
    "calculation on the rows": "SELECT y, {c} AS v, SUM({r} * 2) AS w FROM shop GROUP BY y",
    "case": "SELECT y, SUM(CASE WHEN region = 'EU' THEN {r} ELSE 0 END) AS v FROM shop GROUP BY y",
    "filter": "SELECT y, SUM({r}) FILTER (WHERE region = 'EU') AS v, "
              "COUNT(*) FILTER (WHERE m > 6) AS n FROM shop GROUP BY y",
    "balance beside a filter": "SELECT region, y, {c} AS v, SUM(sales) FILTER (WHERE m > 6) AS w "
                               "FROM shop WHERE y > 2020 GROUP BY region, y HAVING SUM({r}) > 0",
    "renamed field": "SELECT y AS yr, {c} AS v FROM shop GROUP BY y",
    "tested and sorted": "WITH a AS (SELECT y, m FROM shop GROUP BY y, m HAVING {c} > 1000 "
                         "ORDER BY {c} DESC LIMIT 4) SELECT * FROM a",
    "rows": "SELECT COUNT(*) AS n, SUM(q.v) AS v FROM (SELECT region, {r} AS v FROM shop) q",
}


def _comparable(rows):
    def plain(value):
        return round(float(value), 6) if isinstance(value, (Decimal, float, int)) else value
    return sorted((tuple((k, plain(v)) for k, v in row.items()) for row in rows), key=repr)


async def _answer(source, sql, **kwargs):
    rows = await source.run(await compile_source_sql(sql, source.schema, **kwargs))
    return [{k: v for k, v in row.items() if not k.startswith(FLAG)} for row in rows]


def _known(source, statement, rows=_ROWS):
    return source.run(statement.format(c=_BALANCE, r="amount").replace("shop", rows.format(s=source.schema)))


@pytest.mark.parametrize("place", list(_STATEMENTS))
async def test_a_closing_balance_is_used_anywhere_as_in_postgresql(source, place):
    statement = _STATEMENTS[place]
    expected = await _known(source, statement)
    assert expected and any(value for row in expected for value in row.values())
    assert _comparable(await _answer(source, statement.format(c="closing", r="closing"))) == _comparable(expected)


async def test_a_balance_is_not_the_total_of_the_rows(source):
    """The two readings differ on this data, so the cases above can tell."""
    rows = await _answer(source, "WITH a AS (SELECT y, closing AS c, SUM(closing) AS s FROM shop GROUP BY y) "
                                 "SELECT * FROM a")
    assert rows and all(row["c"] < row["s"] for row in rows)


async def test_a_total_under_a_condition_stands_beside_a_time_comparison(source):
    """The rows' own aggregate and a finished value need different reads."""
    rows = await _answer(source, "SELECT y, sales_prior_year AS p, SUM(sales) FILTER (WHERE region = 'EU') AS v "
                                 "FROM shop GROUP BY y")
    totals = {row["y"]: row["v"] for row in await _known(
        source, "SELECT y, SUM(amount) AS v, SUM(amount) FILTER (WHERE region = 'EU') AS e FROM shop GROUP BY y")}
    of_eu = {row["y"]: row["v"] for row in await _known(
        source, "SELECT y, SUM(amount) AS v FROM shop WHERE region = 'EU' GROUP BY y")}
    assert len(rows) == len(totals)
    for row in rows:
        assert row["p"] == totals.get(row["y"] - 1) and row["v"] == of_eu.get(row["y"])


_EVERY_FIELD = {"d", "region", "y", "q", "m", "day"}


@pytest.mark.parametrize("place", ["with", "window", "union", "balance beside a filter", "rows"])
async def test_a_nested_balance_reads_only_the_rows_of_the_persona(source, place):
    limited = persona(_EVERY_FIELD)
    limited.default_filters = {str(label_id("d-region")): "EU"}
    eu = _ROWS.replace("{s}.sales)", "{s}.sales WHERE region = 'EU')")
    expected = await _known(source, _STATEMENTS[place], eu)
    rows = await _answer(source, _STATEMENTS[place].format(c="closing", r="closing"), persona=limited)
    assert _comparable(rows) == _comparable(expected) != _comparable(await _known(source, _STATEMENTS[place]))


@pytest.mark.parametrize("place", list(_STATEMENTS))
async def test_a_balance_outside_the_persona_is_refused_everywhere(source, place):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as refused:
        await compile_source_sql(
            _STATEMENTS[place].format(c="closing", r="closing"), source.schema,
            persona=persona(_EVERY_FIELD, without_measures={"closing"}))
    assert refused.value.status_code == 403


async def test_a_field_outside_the_persona_is_refused_beside_a_balance(source):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as refused:
        await compile_source_sql(
            "SELECT y, closing, SUM(sales) FILTER (WHERE region = 'EU') AS v FROM shop GROUP BY y",
            source.schema, persona=persona(_EVERY_FIELD - {"region"}))
    assert refused.value.status_code == 403


@pytest.mark.parametrize(("query", "message"), [
    ("SELECT y, m, closing FROM shop GROUP BY ROLLUP(y, m)", "UNION ALL"),
    ("SELECT s.y, s.closing FROM shop s JOIN (SELECT DISTINCT y FROM shop) q ON q.y = s.y GROUP BY s.y",
     "in its own subquery"),
    ("WITH a AS (SELECT y, SUM(sales) AS v FROM shop WHERE closing > 3 GROUP BY y) SELECT * FROM a",
     "a condition on the rows cannot use its finished value"),
])
async def test_what_has_no_answer_is_refused_with_the_way_to_ask(source, query, message):
    with pytest.raises(UnsupportedSQL, match=message):
        await compile_source_sql(query, source.schema)
