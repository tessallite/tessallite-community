"""Complex SQL answered in governed parts (Bug-11575, owner ruling 2026-10-17).

Which statements split into model-read parts, how the outer step reads the
staged parts, how part values are typed for staging, and when the statement
is answered at the source instead. The staged answer itself runs against a
real PostgreSQL working area in
``integration/test_phase3_composite_scalar_real_postgres.py``.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from shared.db.runtime import RuntimeDatabaseUnavailable
from shared.db.runtime_workarea_contracts import WorkareaColumn
from src.api import routes
from src.composition import complex_sql_split
from src.composition.complex_sql_split import (
    SplitPart,
    answer_in_parts,
    outer_step_is_type_safe,
    plan_complex_split,
    render_outer_step,
    staging_columns,
)
from src.ir.logical_query import ResultTooLargeError
from src.execution import dispatcher

pytestmark = pytest.mark.unit

_PART = "SELECT region, SUM(amount) AS s FROM modely GROUP BY region"


@pytest.mark.parametrize("sql, parts", [
    pytest.param(
        "WITH t AS (SELECT region, SUM(m.amount) AS s FROM public.modely m GROUP BY region) "
        "SELECT region, s, RANK() OVER (ORDER BY s DESC) AS r FROM t",
        ["SELECT region, SUM(m.amount) AS s FROM modely AS m GROUP BY region"], id="cte"),
    pytest.param(f"SELECT SUM(s) AS total FROM ({_PART}) x", [_PART], id="derived"),
    pytest.param(
        f"{_PART} UNION ALL SELECT 'ALL' AS region, SUM(amount) AS s FROM modely",
        [_PART, "SELECT 'ALL' AS region, SUM(amount) AS s FROM modely"], id="union"),
    pytest.param(
        f"SELECT region, SUM(s) AS s FROM ({_PART}) t GROUP BY ROLLUP (region)",
        [_PART], id="rollup-over-part"),
    pytest.param(f"WITH modely AS ({_PART}) SELECT * FROM modely", [_PART], id="cte-shadows-model"),
    pytest.param("WITH t AS (SELECT region FROM modely GROUP BY region) SELECT region FROM t",
                 ["SELECT region FROM modely GROUP BY region"], id="grouped-without-aggregate"),
])
def test_statements_whose_model_reads_are_parts_split(sql, parts):
    # The relations the binder admits for "modely" named alone and in its
    # public compatibility schema (bind_model_relations, Bug-13636).
    plan = plan_complex_split(
        sql, "postgres", "modely", admitted_relations=(("modely",), ("public", "modely")),
    )
    assert plan is not None
    assert [part.sql for part in plan.parts] == parts


def test_a_qualified_model_read_is_a_part_only_as_an_admitted_relation():
    """A part drops its relation's qualifiers, so a qualifier the binder has
    not admitted never reaches a part (owner decision #247, Bug-13636,
    Bug-18744)."""
    sql = ("WITH t AS (SELECT region, SUM(m.amount) AS s FROM other.modely m GROUP BY region) "
           "SELECT region, s FROM t")
    assert plan_complex_split(sql, "postgres", "modely") is None
    assert plan_complex_split(sql, "postgres", "modely", admitted_relations=(("modely",),)) is None
    public_sql = sql.replace("other.modely", "public.modely")
    assert plan_complex_split(public_sql, "postgres", "modely") is None
    plan = plan_complex_split(sql, "postgres", "modely", admitted_relations=(("other", "modely"),))
    assert [part.sql for part in plan.parts] == [
        "SELECT region, SUM(m.amount) AS s FROM modely AS m GROUP BY region"
    ]


@pytest.mark.parametrize("sql", [
    pytest.param(f"SELECT region FROM ({_PART}) t WHERE s > (SELECT AVG(amount) AS a FROM modely)",
                 id="subquery-in-where"),
    pytest.param("SELECT t.band, COUNT(*) AS n FROM modely m JOIN (VALUES ('a', 0, 1)) "
                 "AS t(band, lo, hi) ON m.amount BETWEEN t.lo AND t.hi GROUP BY t.band",
                 id="model-joined-in-one-scope"),
    pytest.param("SELECT * FROM (SELECT region, SUM(amount) OVER () AS s FROM modely) t",
                 id="window-in-part"),
    pytest.param("SELECT * FROM (SELECT region, SUM(amount) AS s FROM modely "
                 "GROUP BY ROLLUP (region)) t", id="rollup-in-part"),
    pytest.param("SELECT * FROM (SELECT region, amount FROM modely) t", id="row-level-part"),
    pytest.param("SELECT * FROM (SELECT * FROM modely) t", id="star-part"),
    pytest.param("SELECT * FROM (SELECT DISTINCT region, SUM(amount) AS s FROM modely "
                 "GROUP BY region) t", id="distinct-part"),
    pytest.param("SELECT * FROM (SELECT region, SUM(amount) FROM modely GROUP BY region) t",
                 id="unnamed-projection"),
    pytest.param(f"WITH t AS ({_PART}) SELECT * FROM t JOIN other o ON o.r = t.region",
                 id="outer-reads-another-table"),
    pytest.param(_PART, id="nothing-to-split"),
    pytest.param(f"SELECT query_to_xml('select 1', true, true, '') AS x FROM ({_PART}) t",
                 id="unknown-function-in-outer-step"),
    pytest.param(f"SELECT * FROM ({_PART}) t, pg_ls_dir('/') AS d(x)", id="table-function"),
    pytest.param(f"SELECT s, CURRENT_DATE AS d FROM ({_PART}) t", id="clock-in-outer-step"),
    pytest.param(f"SELECT USER AS who FROM ({_PART}) t", id="bare-user"),
    pytest.param(f"SELECT CURRENT_ROLE AS who FROM ({_PART}) t", id="bare-current-role"),
    pytest.param(f"SELECT LOCALTIME AS at FROM ({_PART}) t", id="local-time"),
    pytest.param(f"SELECT LOCALTIMESTAMP AS at FROM ({_PART}) t", id="local-timestamp"),
    pytest.param(f"SELECT s, RANDOM() AS r FROM ({_PART}) t", id="random-in-outer-step"),
    pytest.param(f"WITH x AS (DELETE FROM workarea.y RETURNING *) SELECT * FROM ({_PART}) t",
                 id="data-modifying-cte"),
    pytest.param(f"SELECT * FROM ({_PART}) t FOR UPDATE", id="locking-clause"),
    pytest.param("SELECT * FROM (SELECT region, SUM(amount) AS s FROM other GROUP BY region) t",
                 id="no-model-read"),
    pytest.param(f"SELECT region FROM ({_PART}) t LIMIT ALL", id="limit-without-a-count"),
    pytest.param(f"SELECT region FROM ({_PART}) t ORDER BY s FETCH FIRST 2 ROWS WITH TIES",
                 id="limit-with-ties"),
])
def test_statements_that_cannot_be_governed_part_by_part_are_not_split(sql):
    assert plan_complex_split(sql, "postgres", "modely") is None


@pytest.mark.parametrize("outer", [
    "SELECT TOP (10) PERCENT region, s FROM ({part}) t ORDER BY s",
    "SELECT TOP (2) WITH TIES region, s FROM ({part}) t ORDER BY s",
])
def test_top_percent_and_with_ties_on_the_outer_step_are_answered_at_source(outer):
    assert plan_complex_split(outer.format(part=_PART), "tsql", "modely") is None


def test_plain_top_on_the_outer_step_still_splits():
    plan = plan_complex_split(f"SELECT TOP (2) region, s FROM ({_PART}) t ORDER BY s", "tsql", "modely")
    assert plan is not None


@pytest.mark.parametrize("expression", [
    "CURRENT_DATE", "CURRENT_TIMESTAMP", "NOW()", "STATEMENT_TIMESTAMP()",
    "TRANSACTION_TIMESTAMP()", "CLOCK_TIMESTAMP()", "LOCALTIME", "LOCALTIMESTAMP",
    "RANDOM()", "GEN_RANDOM_UUID()", "SESSION_USER", "CURRENT_USER", "USER",
    "CURRENT_ROLE", "SYSTEM_USER", "CURRENT_SETTING('TimeZone')", "PG_BACKEND_PID()",
    "NEXTVAL('sequence_name')", "unknown_function(amount)",
])
@pytest.mark.parametrize("part", [
    "SELECT MIN({expression}) AS v, SUM(amount) AS s FROM modely",
    "SELECT region, SUM(amount) AS s FROM modely WHERE {expression} IS NOT NULL GROUP BY region",
    "SELECT region, SUM(amount) AS s FROM modely GROUP BY region HAVING {expression} IS NOT NULL",
    "SELECT {expression} AS v, SUM(amount) AS s FROM modely GROUP BY v",
    "SELECT region, SUM(amount) AS s FROM modely GROUP BY region ORDER BY {expression}",
])
def test_parts_keep_volatile_and_session_expressions_in_one_statement(expression, part):
    """F1 / Bug-12359: separate governed executions do not share statement/session state."""
    assert plan_complex_split(
        f"SELECT * FROM ({part.format(expression=expression)}) t", "postgres", "modely",
    ) is None


@pytest.mark.parametrize("column", ['"USER"', 't."USER"', 't."CURRENT_ROLE"', "t.user"])
def test_quoted_and_qualified_columns_are_not_mistaken_for_session_tokens(column):
    part = 'SELECT region AS "USER", SUM(amount) AS "CURRENT_ROLE" FROM modely GROUP BY region'
    if column == "t.user":
        part = 'SELECT region AS "user", SUM(amount) AS s FROM modely GROUP BY region'
    assert plan_complex_split(f"SELECT {column} AS v FROM ({part}) t", "postgres", "modely") is not None


def test_the_outer_step_reads_only_the_staged_parts_in_postgresql():
    plan = plan_complex_split(
        f'WITH t AS ({_PART}) SELECT region, s, ROW_NUMBER() OVER (ORDER BY s) AS "Rank" FROM t',
        "postgres", "modely",
    )
    relation = f"operand_{uuid.uuid4().hex}"
    outer = render_outer_step(plan, [relation])
    assert outer == (
        f'WITH t AS (SELECT "c0" AS region, "c1" AS s FROM "workarea"."{relation}") '
        'SELECT region, s, ROW_NUMBER() OVER (ORDER BY s) AS "Rank" FROM t'
    )
    assert "modely" not in outer


@pytest.mark.parametrize("sql, bounded", [
    pytest.param(f"SELECT region, s FROM ({_PART}) t", "LIMIT 11", id="no-own-limit"),
    pytest.param(f"SELECT region, s FROM ({_PART}) t LIMIT 5", "LIMIT 5", id="smaller-own-limit"),
    pytest.param(f"SELECT region, s FROM ({_PART}) t LIMIT 50 OFFSET 2", "LIMIT 11 OFFSET 2",
                 id="larger-own-limit"),
    pytest.param(f"SELECT region, s FROM ({_PART}) t FETCH FIRST 3 ROWS ONLY", "LIMIT 3",
                 id="fetch-first"),
    pytest.param(f"{_PART} UNION ALL SELECT 'ALL' AS region, SUM(amount) AS s FROM modely",
                 "FROM \"workarea\".\"operand_1\" LIMIT 11", id="set-operation"),
])
def test_the_outer_step_returns_at_most_the_rows_the_caller_may_receive(sql, bounded):
    """Bug-11770: the working area returns no more than the row bound, so the
    result is bounded while it is read (constitution 1.16)."""
    plan = plan_complex_split(sql, "postgres", "modely")
    outer = render_outer_step(plan, [f"operand_{i}" for i in range(len(plan.parts))], row_bound=11)
    assert outer.endswith(bounded)


_TEXT_AND_NUMBER = (WorkareaColumn("c0", "TEXT"), WorkareaColumn("c1", "NUMERIC"))


@pytest.mark.parametrize("sql, safe", [
    pytest.param(f"WITH t AS ({_PART}) SELECT region, RANK() OVER (ORDER BY s DESC) AS r FROM t",
                 True, id="ranks-a-number"),
    pytest.param(f"SELECT region, s FROM ({_PART}) t WHERE s BETWEEN 1 AND 3 ORDER BY s",
                 True, id="compares-a-number"),
    pytest.param(f"SELECT region FROM ({_PART}) t WHERE region = 'UK'", False, id="text-equality"),
    pytest.param(f"SELECT region FROM ({_PART}) t WHERE region <> 'UK'", False, id="text-inequality"),
    pytest.param(f"SELECT region FROM ({_PART}) t WHERE region IS NOT DISTINCT FROM 'UK'", False,
                 id="null-safe-text-equality"),
    pytest.param(f"SELECT region FROM ({_PART}) t WHERE region IN ('UK', 'US')", False, id="text-in"),
    pytest.param(f"SELECT region FROM ({_PART}) t WHERE (region, s) = ('UK', 1)", False,
                 id="row-text-equality"),
    pytest.param(f"SELECT a.region FROM ({_PART}) a JOIN ({_PART}) b ON a.region = b.region", False,
                 id="text-join"),
    pytest.param(f"SELECT region FROM ({_PART}) a JOIN ({_PART}) b USING (region)", False,
                 id="text-using-join"),
    pytest.param(f"SELECT region FROM ({_PART}) a NATURAL JOIN ({_PART}) b", False,
                 id="implicit-join-keys"),
    pytest.param(f"SELECT region FROM ({_PART}) t GROUP BY region", False, id="text-group"),
    pytest.param(f"SELECT region FROM ({_PART}) t GROUP BY ROLLUP (region)", False, id="text-rollup"),
    pytest.param(f"SELECT DISTINCT region FROM ({_PART}) t", False, id="text-distinct"),
    pytest.param(f"SELECT DISTINCT ON (region) s FROM ({_PART}) t", False, id="text-distinct-on"),
    pytest.param(f"SELECT COUNT(DISTINCT region) AS n FROM ({_PART}) t", False, id="text-distinct-count"),
    pytest.param(f"SELECT region FROM ({_PART}) a UNION SELECT region FROM ({_PART}) b", False,
                 id="text-union"),
    pytest.param(f"SELECT region FROM ({_PART}) a INTERSECT ALL SELECT region FROM ({_PART}) b", False,
                 id="text-intersect-all"),
    pytest.param(f"SELECT region FROM ({_PART}) a EXCEPT ALL SELECT region FROM ({_PART}) b", False,
                 id="text-except-all"),
    pytest.param(f"SELECT SUM(s) OVER (PARTITION BY region) AS total FROM ({_PART}) t", False,
                 id="text-window-partition"),
    pytest.param(f"SELECT DISTINCT s FROM ({_PART}) t WHERE s IN (1, 2)", True,
                 id="numeric-equality-in-distinct"),
    pytest.param(f"SELECT s FROM ({_PART}) t GROUP BY ROLLUP(s)", True, id="numeric-rollup"),
    pytest.param(f"SELECT a.s FROM ({_PART}) a JOIN ({_PART}) b ON a.s = b.s", True, id="numeric-join"),
    pytest.param(f"SELECT s FROM ({_PART}) a UNION SELECT s FROM ({_PART}) b", True, id="numeric-union"),
    pytest.param(f"SELECT region FROM ({_PART}) a UNION ALL SELECT region FROM ({_PART}) b", False,
                 id="text-union-all-type-coercion-unproven"),
    pytest.param(f"WITH t AS ({_PART}) SELECT region, RANK() OVER (ORDER BY s DESC) AS place "
                 "FROM t ORDER BY place", True, id="orders-by-a-numeric-alias"),
    pytest.param(f"WITH t AS ({_PART}) SELECT region AS name, s FROM t "
                 "UNION ALL SELECT 'x' AS name, 0 AS s ORDER BY name", False,
                 id="orders-a-set-operation-by-a-text-alias"),
    pytest.param(f"WITH t AS ({_PART}) SELECT region AS r2, s FROM t ORDER BY r2", False,
                 id="orders-renamed-text"),
    pytest.param(f"SELECT region, s FROM ({_PART}) t ORDER BY 1", False, id="orders-text-by-position"),
    pytest.param(f"WITH t AS ({_PART}) SELECT region, ROW_NUMBER() OVER (ORDER BY region) AS n "
                 "FROM t", False, id="ranks-text"),
    pytest.param(f"SELECT MAX(region) AS m FROM ({_PART}) t", False, id="text-maximum"),
    pytest.param(f"SELECT region FROM ({_PART}) t WHERE region > 'b'", False, id="text-comparison"),
    pytest.param(f"SELECT UPPER(region) AS u FROM ({_PART}) t", False, id="case-mapping"),
    pytest.param(f"SELECT SUM(CASE region WHEN 'UK' THEN s ELSE 0 END) AS n FROM ({_PART}) t",
                 False, id="implicit-case-text-equality"),
    pytest.param(f"SELECT COUNT(NULLIF(region, 'UK')) AS n FROM ({_PART}) t",
                 False, id="implicit-nullif-text-equality"),
    pytest.param(f"SELECT CASE s WHEN 1 THEN s ELSE 0 END AS n FROM ({_PART}) t",
                 True, id="implicit-case-numeric-equality"),
    pytest.param(f"SELECT COUNT(NULLIF(s, 1)) AS n FROM ({_PART}) t",
                 True, id="implicit-nullif-numeric-equality"),
])
def test_collation_sensitive_text_operations_are_answered_at_the_source(sql, safe):
    """Bug-11772 (constitution 1.17, 1.18): the working area could order,
    compare or case-map text differently from the source, so only an outer
    step that does none of these over text is answered in parts."""
    plan = plan_complex_split(sql, "postgres", "modely")
    assert outer_step_is_type_safe(plan, [_TEXT_AND_NUMBER] * len(plan.parts)) is safe


def test_outer_step_divisions_follow_the_query_division_rule():
    """As on the one-statement path: numeric division, empty for a zero divisor."""
    import sqlglot
    from sqlglot import exp

    plan = plan_complex_split(
        "SELECT region, s / n AS ratio FROM (SELECT region, SUM(amount) AS s, "
        "COUNT(*) AS n FROM `modely` GROUP BY region) t",
        "bigquery", "modely",
    )
    outer = render_outer_step(plan, ["operand_" + "0" * 32])
    ratio = sqlglot.parse_one(outer, read="postgres").expressions[1]
    assert isinstance(ratio, exp.Alias) and ratio.alias == "ratio"
    division = ratio.this
    assert isinstance(division, exp.Div)
    assert isinstance(division.this, exp.Mul)
    assert division.this.this == exp.column("s")
    multiplier = division.this.expression
    assert isinstance(multiplier, exp.Literal) and multiplier.is_number
    assert not multiplier.is_int and Decimal(multiplier.this) == 1
    assert isinstance(division.expression, exp.Nullif)
    assert division.expression.this == exp.column("n")
    assert division.expression.expression == exp.Literal.number(0)


@pytest.mark.parametrize("expression, safe", [
    ("region", True), ("COUNT(region)", True),
    ("LENGTH(region)", False), ("CAST(region AS TEXT)", False),
    ("region || 'suffix'", False), ("s << 32", False), ("s + 1", False),
    ("COUNT(s)", True),
])
def test_value_storage_types_do_not_prove_original_sql_types(expression, safe):
    """Bug-11846 family: preserve uncertain CHAR/TEXT and integer-width semantics."""
    plan = plan_complex_split(f"SELECT {expression} AS n FROM ({_PART}) t", "postgres", "modely")
    columns = (WorkareaColumn("c0", "TEXT"), WorkareaColumn("c1", "BIGINT"))
    admitted = plan is not None and outer_step_is_type_safe(plan, [columns])
    assert admitted is safe


@pytest.mark.parametrize("dialect", ["postgres", "bigquery", "snowflake", "tsql"])
@pytest.mark.parametrize("expression, safe", [
    ("s", True), ("COUNT(s)", True), ("s > 0", True),
    ("MIN(s)", True), ("MAX(s)", True),
    ("s + s", False), ("s - 1", False), ("s * 10", False),
    ("s / 10", False), ("-s", False), ("SUM(s)", False), ("AVG(s)", False),
    ("ROUND(s, 2)", False), ("CAST(s AS DECIMAL(38, 9))", False),
    ("CAST(1 AS DECIMAL(38, 9)) * 10", False),
    ("COALESCE(s, 0) * 10", False),
])
def test_decimal_transport_does_not_prove_source_arithmetic_range(dialect, expression, safe):
    # The caller dialect does not identify the source engine or decimal type.
    plan = plan_complex_split(f"SELECT {expression} AS n FROM ({_PART}) t", dialect, "modely")
    assert plan is not None
    assert outer_step_is_type_safe(plan, [_TEXT_AND_NUMBER]) is safe


@pytest.mark.asyncio
@pytest.mark.parametrize("force_route", ["source", "aggregate", "pocket", "raw"])
async def test_forced_routes_never_execute_complex_parts(force_route):
    body = routes.ExecuteRequest(model_id=str(uuid.uuid4()), raw_query=f"SELECT s FROM ({_PART}) t",
                                 force_route=force_route)
    db = SimpleNamespace(get=AsyncMock())
    with patch.object(complex_sql_split, "answer_in_parts", new_callable=AsyncMock) as answer:
        result = await routes._execute_complex_in_parts(
            body, routes._parse(body), db, user_identity="user", principal=None,
            current_user=None, service_scope_verified=True, persona_id=None,
            persona=None, tenant_id="tenant",
        )
    assert result is None
    answer.assert_not_awaited()
    db.get.assert_not_awaited()


def test_a_foreign_dialect_statement_is_translated_once_for_the_working_area():
    plan = plan_complex_split(
        "SELECT region, IFNULL(s, 0) AS s FROM (SELECT region, SUM(amount) AS s "
        "FROM `modely` GROUP BY region) t",
        "bigquery", "modely",
    )
    assert plan.parts[0].sql == "SELECT region, SUM(amount) AS s FROM `modely` GROUP BY region"
    outer = render_outer_step(plan, ["operand_" + "0" * 32])
    assert "COALESCE(s, 0)" in outer and "`" not in outer


@pytest.mark.parametrize("dialect, expression", [
    *[("postgres", expression) for expression in (
        "1 << 31", "1 << 32", "1 << 63", "1 << 64",
        "-1 >> 1", "-1 >> 64", "CAST(1 AS BIGINT) << 32",
        "(CASE WHEN s > 0 THEN 1 ELSE 0 END) << 32",
    )],
    *[("bigquery", expression) for expression in (
        "1 << 31", "1 << 32", "1 << 63", "1 << 64",
        "-1 >> 1", "-1 >> 64", "CAST(1 AS INT64) << 32",
        "(CASE WHEN s > 0 THEN 1 ELSE 0 END) << 32",
    )],
    *[("snowflake", expression) for expression in (
        "BITSHIFTLEFT(1, 31)", "BITSHIFTLEFT(1, 32)",
        "BITSHIFTLEFT(1, 63)", "BITSHIFTLEFT(1, 64)",
        "BITSHIFTRIGHT(-1, 1)", "BITSHIFTRIGHT(-1, 64)",
        "BITSHIFTLEFT(CAST(1 AS BIGINT), 32)",
        "BITSHIFTLEFT(CASE WHEN s > 0 THEN 1 ELSE 0 END, 32)",
    )],
    ("spark", "SHIFTLEFT(1, 31)"), ("spark", "SHIFTRIGHT(-1, 1)"),
    ("redshift", "1 << 31"), ("tsql", "1 << 31"),
])
def test_authored_integer_shifts_keep_source_width_and_sign_semantics(dialect, expression):
    """Literals, casts and CASE do not prove cross-dialect shifts."""
    sql = f"SELECT {expression} AS flags FROM (SELECT SUM(amount) AS s FROM modely) t"
    assert plan_complex_split(sql, dialect, "modely") is None


@pytest.mark.parametrize("dialect, expression, safe", [
    ("postgres", "CASE WHEN s > 0 THEN 1 ELSE 0 END", True),
    ("bigquery", "CASE WHEN s > 0 THEN 1 ELSE 0 END", True),
    ("bigquery", "s + 1", False),
])
def test_integer_operations_and_decimal_value_selection_keep_their_semantics(dialect, expression, safe):
    plan = plan_complex_split(
        f"SELECT {expression} AS flags FROM (SELECT SUM(amount) AS s FROM modely) t",
        dialect, "modely",
    )
    assert plan is not None
    assert outer_step_is_type_safe(plan, [(WorkareaColumn("c0", "NUMERIC"),)]) is safe


@pytest.mark.parametrize("expression, safe", [
    ("CAST(d AS TIMESTAMPTZ)", False),
    ("CAST(ts AS TIMESTAMPTZ)", False),
    ("COALESCE(d, TIMESTAMPTZ '2026-01-01 00:00:00+00')", False),
    ("CASE WHEN n > 0 THEN ts ELSE TIMESTAMPTZ '2026-01-01 00:00:00+00' END", False),
    ("d = TIMESTAMPTZ '2026-01-01 00:00:00+00'", False),
    ("ts BETWEEN TIMESTAMPTZ '2026-01-01 00:00:00+00' AND TIMESTAMPTZ '2026-01-02 00:00:00+00'", False),
    ("d AT TIME ZONE 'America/New_York'", False),
    ("CAST(ts AT TIME ZONE 'UTC' AS DATE)", False),
    ("EXTRACT(HOUR FROM TIMESTAMP '2026-01-01 00:00:00' AT TIME ZONE 'UTC')", False),
    ("TO_TIMESTAMP('2026-01-01', 'YYYY-MM-DD')", False),
    ("EXTRACT(HOUR FROM TO_TIMESTAMP(0))", False),
    ("ts AT TIME ZONE 'America/New_York'", True),
    ("CAST(d AS TIMESTAMP) AT TIME ZONE 'America/New_York'", True),
    ("CAST(d AS TIMESTAMP)", True), ("CAST(ts AS DATE)", True),
    ("COALESCE(ts, CAST(d AS TIMESTAMP))", True),
])
def test_temporal_conversions_must_not_inherit_the_runtime_session(expression, safe):
    """Bug-12115: explicit/implicit zoned conversions share one admission rule."""
    plan = plan_complex_split(
        f"SELECT {expression} AS v FROM (SELECT day AS d, at AS ts, SUM(amount) AS n "
        "FROM modely GROUP BY day, at) t", "postgres", "modely",
    )
    columns = (WorkareaColumn("c0", "DATE"), WorkareaColumn("c1", "TIMESTAMP"),
               WorkareaColumn("c2", "NUMERIC"))
    admitted = plan is not None and outer_step_is_type_safe(plan, [columns])
    assert admitted is safe


@pytest.mark.parametrize("dialect", ["postgres", "snowflake"])
@pytest.mark.parametrize("target", ["TEXT", "VARCHAR"])
def test_staged_timestamp_text_uses_the_source_format(dialect, target):
    plan = plan_complex_split(
        f"SELECT CAST(ts AS {target}) AS v FROM "
        "(SELECT at AS ts, SUM(amount) AS n FROM modely GROUP BY at) t",
        dialect, "modely",
    )
    assert plan is not None
    assert not outer_step_is_type_safe(
        plan, [(WorkareaColumn("c0", "TIMESTAMP"), WorkareaColumn("c1", "NUMERIC"))],
    )


@pytest.mark.parametrize("expression", [
    "CAST(d AS TEXT)",
    "ts || ''",
    "LOWER(ts)",
    "LENGTH(ts)",
    "CAST(CAST(ts AS TIME) AS TEXT)",
])
def test_temporal_text_format_stays_on_source(expression):
    plan = plan_complex_split(
        f"SELECT {expression} AS v FROM "
        f"(SELECT at AS ts, day AS d, SUM(amount) AS n FROM modely GROUP BY at, day) t",
        "postgres", "modely",
    )
    assert plan is not None
    assert not outer_step_is_type_safe(plan, [(
        WorkareaColumn("c0", "TIMESTAMP"), WorkareaColumn("c1", "DATE"),
        WorkareaColumn("c2", "NUMERIC"),
    )])


@pytest.mark.parametrize("literal, safe", [
    ("01/02/2020", False),
    ("2020-02-01", True),
    ("CAST('01/02/2020' AS TEXT)", False),
    ("CAST('2020-02-01' AS TEXT)", True),
    ("'2020-' || '02-01'", False),
])
def test_date_literal_keeps_the_source_date_style_when_ambiguous(literal, safe):
    value = literal if literal.startswith(("CAST(", "'2020-'")) else f"'{literal}'"
    plan = plan_complex_split(
        f"SELECT d FROM (SELECT day AS d, SUM(amount) AS n "
        f"FROM modely GROUP BY day) t WHERE d = CAST({value} AS DATE)",
        "postgres", "modely",
    )
    if not safe and plan is None:
        return
    assert plan is not None
    assert outer_step_is_type_safe(
        plan, [(WorkareaColumn("c0", "DATE"), WorkareaColumn("c1", "NUMERIC"))],
    ) is safe


@pytest.mark.parametrize("literal, target, safe", [
    ("2024-01-01", "TIMESTAMP", True),
    ("2024-01-01 12:30", "TIMESTAMP", True),
    ("12:30", "TIME", True),
    ("01/02/2020", "TIMESTAMP", False),
])
def test_iso_temporal_literals_keep_split_eligibility(literal, target, safe):
    """Accept unambiguous ISO forms and refuse DateStyle input."""
    plan = plan_complex_split(
        f"SELECT CAST('{literal}' AS {target}) AS v FROM "
        "(SELECT day AS d, SUM(amount) AS n FROM modely GROUP BY day) t",
        "postgres", "modely",
    )
    if not safe and plan is None:
        return
    assert plan is not None
    assert outer_step_is_type_safe(
        plan, [(WorkareaColumn("c0", "DATE"), WorkareaColumn("c1", "NUMERIC"))],
    ) is safe


def test_text_column_date_conversion_needs_literal_proof():
    plan = plan_complex_split(
        "SELECT CAST(s AS DATE) FROM "
        "(SELECT region AS s, SUM(amount) AS n FROM modely GROUP BY region) t",
        "postgres", "modely",
    )
    assert plan is not None
    assert not outer_step_is_type_safe(
        plan, [(WorkareaColumn("c0", "TEXT"), WorkareaColumn("c1", "NUMERIC"))],
    )


@pytest.mark.parametrize("note_count", [0, 1, 2])
def test_split_reason_keeps_one_public_note_and_no_private_diagnostics(note_count):
    """Bug-12116: extend the existing composite public-note policy."""
    from src.rewrite.period_operations import UNPROVEN_COUNTERPART_NOTE

    parts = [routes.ExecuteResponse(
        rows=[], columns=[], route_type="source", aggregate_id=None,
        execution_ms=0, bytes_processed=0, rows_returned=0,
        reason="private child diagnostic SELECT _period_correspondence__0",
        comparison_unavailable=index < note_count,
    ) for index in range(2)]
    prefix = "complex SQL answered from 2 governed part(s): source, source"
    assert routes._composite_reason(parts, reason=prefix) == prefix + (
        ". " + UNPROVEN_COUNTERPART_NOTE if note_count else ""
    )


@pytest.mark.parametrize("expression", [
    "DATE_TRUNC(day, WEEK)", "TIMESTAMP_TRUNC(day, WEEK)",
    "DATETIME_TRUNC(day, WEEK)", "DATE_TRUNC(day, WEEK(SUNDAY))",
    "DATE_TRUNC(day, WEEK(MONDAY))", "EXTRACT(WEEK FROM day)",
])
def test_authored_week_semantics_must_be_proven_before_runtime_execution(expression):
    """Bug-12055: BigQuery week boundaries/numbering cannot silently become PostgreSQL's."""
    sql = f"SELECT {expression} AS week_start FROM (SELECT day, SUM(amount) AS s FROM modely GROUP BY day) t"
    assert plan_complex_split(sql, "bigquery", "modely") is None


def test_authored_week_expression_inside_a_governed_part_stays_at_its_source():
    plan = plan_complex_split(
        "SELECT week_start, s FROM (SELECT DATE_TRUNC(day, WEEK) AS week_start, "
        "SUM(amount) AS s FROM modely GROUP BY week_start) t", "bigquery", "modely",
    )
    assert plan is not None


@pytest.mark.parametrize("dialect, expression", [
    ("tsql", "DATEPART(WEEK, day)"), ("tsql", "DATEPART(wk, day)"),
    ("tsql", "DATEPART(ww, day)"), ("tsql", "DATEPART(ISO_WEEK, day)"),
    ("tsql", "DATETRUNC(week, day)"),
    ("snowflake", "EXTRACT(WEEK FROM day)"),
    ("snowflake", "DATE_PART('weekofyear', day)"),
    ("snowflake", "WEEK(day)"), ("snowflake", "WEEKISO(day)"),
    ("snowflake", "YEAROFWEEK(day)"),
    ("snowflake", "DATE_TRUNC('WEEK', day)"),
    ("snowflake", "LAST_DAY(day, 'week')"), ("snowflake", "DATEDIFF('wk', day, day)"),
    ("snowflake", "TIMESTAMPDIFF(week, day, day)"),
    *[("snowflake", f"{function}(day)") for function in ("DAYOFWEEK", "DAYOFWEEKISO")],
    *[("snowflake", expression) for unit in (
        "dayofweek", "weekday", "dow", "dw", "dayofweek_iso", "dayofweekiso",
        "weekday_iso", "dow_iso", "dw_iso",
    ) for expression in (f"EXTRACT({unit} FROM day)", f"DATE_PART('{unit}', day)")],
    ("tsql", "DATEPART(weekday, day)"), ("tsql", "DATEPART(dw, day)"),
])
def test_source_week_operations_stay_at_source_without_equivalence(dialect, expression):
    """Bug-12339, F2 / Bug-12360: source week/weekday rules never become runtime rules."""
    inner = "SELECT day, SUM(amount) AS s FROM modely GROUP BY day"
    assert plan_complex_split(
        f"SELECT {expression} AS w FROM ({inner}) t", dialect, "modely",
    ) is None
    # The same operation remains eligible inside its governed source read.
    assert plan_complex_split(
        f"SELECT w, s FROM (SELECT {expression} AS w, SUM(amount) AS s "
        "FROM modely GROUP BY day) t", dialect, "modely",
    ) is not None


@pytest.mark.parametrize("day", ["2020-12-31", "2021-01-01", "2024-12-30", "2025-01-01"])
@pytest.mark.parametrize("dialect, expression", [
    ("tsql", "DATEPART(WEEK, CAST('{day}' AS DATE))"),
    ("snowflake", "EXTRACT(WEEK FROM CAST('{day}' AS DATE))"),
])
def test_source_week_year_boundaries_cannot_be_evaluated_in_runtime(dialect, expression, day):
    assert plan_complex_split(
        f"SELECT {expression.format(day=day)} AS w FROM ({_PART}) t", dialect, "modely",
    ) is None


@pytest.mark.parametrize("dialect, expression", [
    # Each pair crosses one boundary; PostgreSQL's elapsed-time rendering gives 0.
    ("snowflake", "DATEDIFF(month, CAST('2026-01-31' AS DATE), CAST('2026-02-01' AS DATE))"),
    ("snowflake", "TIMESTAMPDIFF(year, CAST('2025-12-31' AS DATE), CAST('2026-01-01' AS DATE))"),
    ("snowflake", "DATEDIFF(day, CAST('2026-01-31 23:00' AS TIMESTAMP), CAST('2026-02-01 01:00' AS TIMESTAMP))"),
    ("tsql", "DATEDIFF(year, CAST('2025-12-31' AS DATE), CAST('2026-01-01' AS DATE))"),
    ("redshift", "DATEDIFF(quarter, CAST('2026-03-31' AS DATE), CAST('2026-04-01' AS DATE))"),
    ("bigquery", "DATE_DIFF(DATE '2026-02-01', DATE '2026-01-31', MONTH)"),
    ("bigquery", "DATE_DIFF(DATE '2026-01-01', DATE '2025-12-31', YEAR)"),
])
def test_source_boundary_counting_date_differences_stay_at_source(dialect, expression):
    """Bug-13195: a source DATEDIFF counts unit boundaries, not elapsed time."""
    assert plan_complex_split(f"SELECT {expression} AS n FROM ({_PART}) t", dialect, "modely") is None


@pytest.mark.parametrize("unit", ["WEEK", "DOW", "ISODOW"])
def test_postgres_iso_week_operations_still_split(unit):
    assert plan_complex_split(
        f"SELECT EXTRACT({unit} FROM day) AS w "
        "FROM (SELECT day, SUM(amount) AS s FROM modely GROUP BY day) t",
        "postgres", "modely",
    ) is not None


def _part(*names, aggregates=None):
    return SplitPart(sql="", output_names=names, aggregates=aggregates or (None,) * len(names))


def test_staged_columns_take_exact_types_from_the_part_values():
    part = _part("label", "total", "n", "day", "at", "flag", "id",
                 aggregates=(None, "sum", "count", None, None, None, None))
    rows = [
        {"label": "a", "total": Decimal("1.5"), "n": 2, "day": date(2026, 1, 1),
         "at": datetime(2026, 1, 1, 12), "flag": True, "id": uuid.uuid4()},
        {"label": None, "total": Decimal("2.25"), "n": 3, "day": None, "at": None, "flag": None, "id": None},
    ]
    columns = staging_columns(part, rows, list(part.output_names))
    assert [(c.name, c.sql_type) for c in columns] == [
        ("c0", "TEXT"), ("c1", "NUMERIC"), ("c2", "BIGINT"), ("c3", "DATE"),
        ("c4", "TIMESTAMP"), ("c5", "BOOLEAN"), ("c6", "UUID"),
    ]


def test_a_zoned_timestamp_is_not_staged():
    """The working area would read it in its own session time zone."""
    zoned = [{"at": datetime(2026, 1, 1, tzinfo=timezone.utc)}]
    assert staging_columns(_part("at"), zoned, ["at"]) is None


@pytest.mark.parametrize("values", [[2.5], [Decimal("1.0"), 2.5], [1, 2.5]])
def test_float_results_are_not_coerced_to_numeric_for_outer_calculations(values):
    """Bug-11846: source floating semantics must survive outer expressions."""
    assert staging_columns(_part("v"), [{"v": value} for value in values], ["v"]) is None


def test_empty_or_null_columns_need_a_proven_type_and_mixed_columns_are_not_staged():
    """Bug-11846: no observed value does not establish a source numeric type."""
    part = _part("total", "low", aggregates=("sum", "min"))
    assert staging_columns(part, [], ["total", "low"]) is None
    assert staging_columns(part, [{"total": None, "low": None}], ["total", "low"]) is None
    assert [c.sql_type for c in staging_columns(_part("n", aggregates=("count",)), [], ["n"])] == ["NUMERIC"]
    assert [c.sql_type for c in staging_columns(
        _part("v"), [{"v": 1}, {"v": Decimal("2.5")}], ["v"])] == ["NUMERIC"]
    assert staging_columns(_part("v"), [{"v": 1}, {"v": "x"}], ["v"]) is None


def test_a_part_answer_with_other_column_names_is_not_staged():
    """Positions are trusted only when the answer names its columns as the
    part projects them; otherwise two values could be swapped."""
    part = _part("region", "s")
    assert staging_columns(part, [{"s": 1, "region": "a"}], ["s", "region"]) is None


def _plan():
    return plan_complex_split(f"SELECT s AS total FROM ({_PART}) x", "postgres", "modely")


@pytest.mark.asyncio
async def test_no_part_runs_when_the_working_area_is_unavailable():
    run_part = AsyncMock()
    with patch(
        "src.composition.row_aligned_runtime.assert_workarea_admits_cold_operands",
        new=AsyncMock(side_effect=RuntimeDatabaseUnavailable("not configured")),
    ):
        answer = await answer_in_parts(
            _plan(), run_part, tenant_id="t", project_id=uuid.uuid4(),
            model_id=uuid.uuid4(), row_limit=None, statement_timeout_seconds=120,
            session_factory=object(),
        )
    assert answer is None
    run_part.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    SimpleNamespace(truncated=True, rows=[{"region": "a", "s": Decimal("1")}], columns=["region", "s"]),
    SimpleNamespace(truncated=False, rows=[{"s": 1, "region": "a"}], columns=["s", "region"]),
], ids=["part-exceeds-its-share", "part-columns-out-of-order"])
async def test_a_part_that_cannot_be_staged_answers_at_the_source(response):
    run_part = AsyncMock(return_value=response)
    reserve = AsyncMock()
    with patch(
        "src.composition.row_aligned_runtime.assert_workarea_admits_cold_operands",
        new=AsyncMock(return_value=None),
    ), patch.object(complex_sql_split, "reserve_workarea_generation", reserve), patch.object(
        complex_sql_split, "_result_max_rows", return_value=1000,
    ):
        answer = await answer_in_parts(
            _plan(), run_part, tenant_id="t", project_id=uuid.uuid4(),
            model_id=uuid.uuid4(), row_limit=None, statement_timeout_seconds=120,
            session_factory=object(),
        )
    assert answer is None
    run_part.assert_awaited_once()
    assert run_part.await_args.args[0] == _PART
    reserve.assert_not_awaited()


class _OuterResult:
    def __init__(self, rows):
        self._rows = rows

    def keys(self):
        return ["total"]

    async def __aiter__(self):
        for row in self._rows:
            yield tuple(row.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("read_mode", ["buffered", "streamed", "router-413"])
async def test_a_part_uses_its_admitted_bytes_and_overflow_stops_staging(read_mode):
    """Bug-11848: a wide part stops before any reservation."""
    from fastapi import HTTPException
    from shared.source_executor import _ResultBudget

    plan = _plan()
    limits_seen = []

    async def run_part(_sql, _row_limit):
        limits_seen.append(dispatcher.effective_max_bytes())
        if read_mode == "streamed":
            _ResultBudget(None, dispatcher.effective_max_bytes()).add(["x" * 1500])
        if read_mode == "router-413":
            raise HTTPException(status_code=413, detail="Result exceeds its byte allowance")
        return SimpleNamespace(truncated=False, rows=[{"region": "x" * 1500, "s": 1}], columns=["region", "s"])

    reserve = AsyncMock(side_effect=AssertionError("an oversized part must never be reserved"))
    with patch(
        "src.composition.row_aligned_runtime.assert_workarea_admits_cold_operands",
        new=AsyncMock(return_value=200),
    ), patch.object(dispatcher, "system_snapshot_get", return_value=10_000), patch.object(
        complex_sql_split, "reserve_workarea_generation", reserve,
    ), patch.object(complex_sql_split, "_result_max_rows", return_value=1000):
        answer = await answer_in_parts(
            plan, run_part, tenant_id="t", project_id=uuid.uuid4(), model_id=uuid.uuid4(),
            row_limit=None, statement_timeout_seconds=120, session_factory=object(),
        )
        assert dispatcher.effective_max_bytes() == 10_000
    assert answer is None
    assert limits_seen == [200]
    reserve.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [
    f"SELECT a.s, b.s FROM ({_PART}) a CROSS JOIN ({_PART}) b",
    f"WITH a AS ({_PART}), b AS ({_PART}) SELECT a.s, b.s FROM a CROSS JOIN b",
    f"{_PART} UNION ALL {_PART}",
])
async def test_several_model_reads_are_each_answered_as_a_governed_part(sql):
    """Bug-13654 (constitution 4.12): every model read is its own part, whatever their number."""
    plan = plan_complex_split(sql, "postgres", "modely")
    assert plan is not None and len(plan.parts) == 2
    answered = AsyncMock(return_value="answered in parts")
    with patch.object(complex_sql_split, "answer_parts", answered):
        answer = await answer_in_parts(
            plan, AsyncMock(), tenant_id="t", project_id=uuid.uuid4(), model_id=uuid.uuid4(),
            row_limit=None, statement_timeout_seconds=120, session_factory=object(),
        )
    assert answer == "answered in parts"
    assert answered.await_args.args[0] == plan.parts


@pytest.mark.asyncio
async def test_part_security_refusals_propagate_under_the_byte_allowance():
    from fastapi import HTTPException

    with patch(
        "src.composition.row_aligned_runtime.assert_workarea_admits_cold_operands",
        new=AsyncMock(return_value=200),
    ), pytest.raises(HTTPException) as refused:
        await answer_in_parts(
            _plan(), AsyncMock(side_effect=HTTPException(status_code=403, detail="denied")),
            tenant_id="t", project_id=uuid.uuid4(), model_id=uuid.uuid4(), row_limit=None,
            statement_timeout_seconds=120, session_factory=object(),
        )
    assert refused.value.status_code == 403


class _OuterSession:
    def __init__(self, rows):
        self.rows, self.statements = rows, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, statement):
        self.statements.append(str(statement))

    async def stream(self, statement):
        self.statements.append(str(statement))
        return _OuterResult(self.rows)


async def _answer_with_outer_rows(rows, *, row_limit, max_rows, max_bytes=10_000_000):
    session = _OuterSession(rows)
    part = SimpleNamespace(truncated=False, rows=[{"region": "a", "s": Decimal("1")}], columns=["region", "s"])
    reservation = SimpleNamespace(relation_name="operand_" + "0" * 32, generation_id=uuid.uuid4())
    with patch(
        "src.composition.row_aligned_runtime.assert_workarea_admits_cold_operands",
        new=AsyncMock(return_value=None),
    ), patch.object(complex_sql_split, "reserve_workarea_generation",
                    AsyncMock(return_value=reservation)), patch.object(
        complex_sql_split, "build_operand_relation", AsyncMock(),
    ), patch.object(complex_sql_split, "retire_workarea_generation", AsyncMock()), patch.object(
        complex_sql_split, "_result_max_rows", return_value=max_rows,
    ), patch.object(complex_sql_split, "effective_max_bytes", return_value=max_bytes):
        answer = await answer_in_parts(
            _plan(), AsyncMock(return_value=part), tenant_id="t", project_id=uuid.uuid4(),
            model_id=uuid.uuid4(), row_limit=row_limit, statement_timeout_seconds=7,
            session_factory=lambda: session,
        )
    return answer, session.statements


@pytest.mark.asyncio
@pytest.mark.parametrize("row_limit, returned, truncated", [
    (2, 2, True), (3, 3, True), (None, 3, False),
], ids=["below-max-rows", "equal-to-max-rows", "no-row-limit"])
async def test_a_row_limit_up_to_max_rows_truncates(row_limit, returned, truncated):
    """Bug-11773: a caller row limit no larger than result.max_rows truncates
    the answer and reports it, as the ordinary execute path does."""
    rows = [{"total": index} for index in range(4)][: 3 if row_limit is None else 4]
    answer, _statements = await _answer_with_outer_rows(rows, row_limit=row_limit, max_rows=3)
    assert len(answer.rows) == returned
    assert answer.truncated is truncated


@pytest.mark.asyncio
async def test_more_rows_than_max_rows_without_a_smaller_limit_is_too_large():
    with pytest.raises(ResultTooLargeError):
        await _answer_with_outer_rows([{"total": i} for i in range(5)], row_limit=10, max_rows=3)


@pytest.mark.asyncio
async def test_the_outer_step_runs_read_only_under_the_part_time_limit_and_row_bound():
    """Bug-11770: the outer step has the parts' query time limit and asks the
    working area for at most one row more than the caller may receive."""
    answer, statements = await _answer_with_outer_rows([{"total": 1}], row_limit=2, max_rows=3)
    assert statements[:2] == ["SET TRANSACTION READ ONLY", "SET LOCAL statement_timeout = 7000"]
    assert statements[2].endswith("LIMIT 3") and answer.outer_sql == statements[2]


@pytest.mark.asyncio
async def test_an_outer_step_result_larger_than_the_byte_cap_is_too_large():
    """Bug-11785: the outer step's rows are counted against the source path's
    byte cap while they are read (constitution 1.16)."""
    with pytest.raises(ResultTooLargeError, match="bytes"):
        await _answer_with_outer_rows(
            [{"total": "x" * 600}, {"total": "y" * 600}], row_limit=None, max_rows=3, max_bytes=1000,
        )


def _part_response(version="v1", epoch=1, freshness=None):
    return routes.ExecuteResponse(
        rows=[], columns=[], route_type="source", aggregate_id=None, execution_ms=0,
        bytes_processed=0, rows_returned=0, executed_deployed_version_id=version,
        executed_deploy_epoch=epoch, freshness=freshness,
    )


def test_a_composite_answer_carries_the_deployment_its_parts_read():
    """Bug-11771: a grouped read compares the deployment of each answer it
    combines; a composite answer reports the one its parts read."""
    live = routes.ResultFreshness(is_live=True, is_stale=False)
    older = routes.ResultFreshness(last_refreshed_at=datetime(2026, 1, 1), is_live=False, is_stale=True)
    newer = routes.ResultFreshness(last_refreshed_at=datetime(2026, 2, 1), is_live=False, is_stale=False)
    filtered = _part_response(freshness=older)
    filtered.persona_defaults_applied = True
    evidence = routes._composite_part_evidence(
        [_part_response(freshness=live), _part_response(freshness=newer), filtered]
    )
    assert evidence["persona_defaults_applied"]
    assert evidence["executed_deployed_version_id"] == "v1"
    assert evidence["executed_deploy_epoch"] == 1
    assert evidence["freshness"] == routes.ResultFreshness(
        last_refreshed_at=datetime(2026, 1, 1), is_live=False, is_stale=True,
    )
    assert routes._composite_part_evidence([_part_response(freshness=live)])["freshness"] == live
    assert routes._composite_part_evidence(
        [_part_response(freshness=live), _part_response(freshness=None)]
    )["freshness"] is None


def test_parts_keep_each_invalidation_with_its_refresh_when_a_part_has_no_freshness():
    first_time = datetime(2026, 10, 2)
    latest_time = datetime(2026, 10, 3)
    first = routes.ResultFreshness(
        is_live=True, is_stale=False, source_invalidated_at=first_time,
        last_refreshed_at=datetime(2026, 10, 1),
    )
    latest = routes.ResultFreshness(is_live=True, is_stale=False, source_invalidated_at=latest_time)
    result = routes._composite_part_evidence([
        _part_response(freshness=first), _part_response(), _part_response(freshness=latest),
    ])["freshness"]
    assert result.is_live is False
    assert result.source_invalidated_at == latest_time
    assert result.last_refreshed_at is None
    assert [
        (pair.invalidated_at, pair.last_refreshed_at) for pair in result.source_invalidations
    ] == [(latest_time, None), (first_time, first.last_refreshed_at)]


@pytest.mark.parametrize("other", [
    pytest.param(("v2", 1), id="another-version"), pytest.param(("v1", 2), id="another-epoch"),
])
def test_parts_read_from_different_deployments_are_refused(other):
    with pytest.raises(routes.HTTPException) as refused:
        routes._composite_part_evidence([_part_response(), _part_response(*other)])
    assert refused.value.status_code == 409


def test_snowflake_week_start_seven_keeps_outer_week_truncation_at_source():
    # Snowflake WEEK_START=7 makes Sunday 2026-10-25 a boundary; the
    # PostgreSQL work area would truncate it to Monday 2026-10-19.
    sql = (
        "SELECT DATE_TRUNC('WEEK', day) AS week_start, s "
        "FROM (SELECT day, SUM(amount) AS s FROM modely GROUP BY day) t"
    )
    assert plan_complex_split(sql, "snowflake", "modely") is None
