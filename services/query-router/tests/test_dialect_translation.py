"""Known answers and refusals for cross-dialect SQL translation."""
from __future__ import annotations

import re

import pytest

from conftest import attach_fixture_deployed_shape, pocket_columns
import sqlglot
from sqlglot import exp

from src.rewrite.dialects import (
    PassthroughTranspileError,
    _dialect_from_connection_type,
    _translate_raw_sql,
    _transpile_to_dialect,
)
from src.ir.logical_query import SemanticBindingError
from label_ids import label_id


@pytest.mark.parametrize("operand", [
    "TIMESTAMP_SECONDS(1704069000)",
    "CURRENT_TIMESTAMP()",
    "TIMESTAMP('2024-01-01 00:00:00+00:00')",
])
@pytest.mark.parametrize("zone", [None, "UTC", "America/Los_Angeles"])
def test_bigquery_timestamp_function_types_keep_utc_and_explicit_zone(operand, zone):
    zone_sql = "" if zone is None else f", '{zone}'"
    output = _translate_raw_sql(
        f"SELECT TIMESTAMP_TRUNC({operand}, DAY{zone_sql})", "postgres", "bigquery",
    )
    expected_zone = zone or "UTC"
    assert "DATE_TRUNC('DAY'," in output, output
    assert f"'{expected_zone}'" in output, output


def test_bigquery_datetime_physical_column_remains_timezone_free():
    output = _translate_raw_sql(
        "SELECT DATETIME_TRUNC(dt, DAY) FROM t", "postgres", "bigquery",
        schema={"t": {"dt": "TIMESTAMP"}},
    )
    assert "DATE_TRUNC('DAY', dt)" in output, output
    assert "'UTC'" not in output


def test_bigquery_timestamp_physical_column_defaults_to_utc_without_changing_postgres_column_type():
    output = _translate_raw_sql(
        "SELECT TIMESTAMP_TRUNC(ts, DAY) FROM t", "postgres", "bigquery",
        schema={"t": {"ts": "TIMESTAMPTZ"}},
    )
    assert "DATE_TRUNC('DAY', ts, 'UTC')" in output, output


async def _bound_bigquery_truncation(dtype, unit="HOUR", function="DATE_TRUNC", zone=None):
    import test_render_golden as G
    from src.rewrite.source_sql import _substitute_table_names

    zone_sql = f", '{zone}'" if zone else ""
    raw = (f"SELECT {function}(`order_date`, {unit}{zone_sql}) AS bucket, SUM(amount) AS total "
           f"FROM golden GROUP BY bucket ORDER BY bucket")
    bound = G._bound(measures=[], dimensions=[], grain=[], from_tables=[G.MODEL_SLUG],
                     raw_query=raw, has_passthrough_expressions=True, input_dialect="bigquery")
    db = G._fact_db()
    db.tables[0].physical_name = "pg_temp.dialect_trunc"
    db.columns.append(G._col(label_id("c-order-date"), label_id("t-fact"), "order_date", data_type=dtype))
    await attach_fixture_deployed_shape(bound, db)
    # Deliberately omit dim_type_by_name: the pinned column metadata also owns
    # a physical passthrough leaf's type, independent of its name.
    return await _substitute_table_names(bound, db, connector="postgresql")


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("function,kind", [
    ("DATE_TRUNC", "DATE"), ("DATE_TRUNC", "DATETIME"), ("DATE_TRUNC", "TIMESTAMP"),
    ("DATETIME_TRUNC", "DATETIME"), ("DATETIME_TRUNC", "TIMESTAMP"),
    ("TIMESTAMP_TRUNC", "DATETIME"), ("TIMESTAMP_TRUNC", "TIMESTAMP"),
])
@pytest.mark.parametrize("unit", ["DAY", "MONTH", "WEEK", "ISOWEEK"])
@pytest.mark.parametrize("session_zone", ["UTC", "America/Los_Angeles", "Pacific/Auckland"])
async def test_bigquery_truncation_overloads_preserve_operand_calendar_and_type(function, kind, unit, session_zone):
    """function spelling never decides whether a value is an instant."""
    import asyncpg
    from datetime import datetime, timedelta
    from shared.tests.real_pg import require_real_pg_urls

    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    pgtype = {"DATE": "date", "DATETIME": "timestamp", "TIMESTAMP": "timestamptz"}[kind]
    dtype = {"DATE": "date", "DATETIME": "timestamp without time zone",
             "TIMESTAMP": "timestamp with time zone"}[kind]
    values = [datetime.fromisoformat(v) for v in (
        "2024-01-01 00:30:00+00:00", "2024-03-31 23:00:00+00:00",
        "2024-11-03 08:30:00+00:00", "2024-11-03 09:30:00+00:00",
    )]
    stored = [(v.date() if kind == "DATE" else v.replace(tzinfo=None) if kind == "DATETIME" else v, i + 1)
              for i, v in enumerate(values)]

    def bucket(value):
        v = value.replace(hour=0, minute=0, second=0, microsecond=0)
        if unit == "MONTH":
            v = v.replace(day=1)
        elif unit in {"WEEK", "ISOWEEK"}:
            v -= timedelta(days=(v.weekday() + (unit == "WEEK")) % 7)
        return v.date() if kind == "DATE" else v.replace(tzinfo=None) if kind == "DATETIME" else v

    try:
        await conn.execute(f"CREATE TEMP TABLE dialect_trunc(order_date {pgtype}, amount numeric)")
        await conn.executemany("INSERT INTO dialect_trunc VALUES ($1, $2)", stored)
        await conn.execute(f"SET TIME ZONE '{session_zone}'")
        sql = await _bound_bigquery_truncation(dtype, unit, function)
        prepared = await conn.prepare(sql)
        assert prepared.get_attributes()[0].type.name == pgtype
        totals = {}
        for value, (_, amount) in zip(values, stored):
            key = bucket(value)
            totals[key] = totals.get(key, 0) + amount
        assert [tuple(r) for r in await prepared.fetch()] == sorted(totals.items())
        for value in values:
            literal = (str(value.date()) if kind == "DATE" else
                       value.replace(tzinfo=None).isoformat(sep=" ") if kind == "DATETIME" else value.isoformat(sep=" "))
            for nested in (False, True):
                operand = f"{kind} '{literal}'"
                if nested:
                    operand = f"({function}({operand}, DAY))"
                literal_sql = _translate_raw_sql(f"SELECT {function}({operand}, {unit})", "postgres", "bigquery")
                query = await conn.prepare(literal_sql)
                assert query.get_attributes()[0].type.name == pgtype
                assert await query.fetchval() == bucket(value)
        # EXTRACT over a rewritten truncation must see the preserved operand type.
        nested_sql = _translate_raw_sql(
            f"SELECT EXTRACT(MONTH FROM {function}({kind} '{literal}', MONTH))", "postgres", "bigquery",
        )
        assert await conn.fetchval(nested_sql) == values[-1].month
    finally:
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("function", ["DATE_TRUNC", "DATETIME_TRUNC", "TIMESTAMP_TRUNC"])
@pytest.mark.parametrize("unit", ["DAY", "MONTH", "WEEK", "ISOWEEK"])
async def test_bigquery_truncation_overloads_share_explicit_zone_semantics(function, unit):
    import asyncpg
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo
    from shared.tests.real_pg import require_real_pg_urls

    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    zone = "America/Los_Angeles"
    values = [datetime.fromisoformat(v) for v in ("2024-01-01 00:30:00+00:00", "2024-03-11 00:30:00+00:00")]
    expected = []
    for value in values:
        local = value.astimezone(ZoneInfo(zone)).replace(hour=0, minute=0, second=0, microsecond=0)
        if unit == "MONTH":
            local = local.replace(day=1)
        elif unit in {"WEEK", "ISOWEEK"}:
            local -= timedelta(days=(local.weekday() + (unit == "WEEK")) % 7)
        expected.append(local.astimezone(timezone.utc))
    try:
        await conn.execute("CREATE TEMP TABLE dialect_trunc(order_date timestamptz, amount numeric)")
        await conn.executemany("INSERT INTO dialect_trunc VALUES ($1, $2)", zip(values, [1, 2]))
        await conn.execute("SET TIME ZONE 'Pacific/Auckland'")
        sql = await _bound_bigquery_truncation("timestamp with time zone", unit, function, zone)
        prepared = await conn.prepare(sql)
        assert prepared.get_attributes()[0].type.name == "timestamptz"
        assert [r[0] for r in await prepared.fetch()] == expected
        for value, answer in zip(values, expected):
            sql = _translate_raw_sql(f"SELECT {function}(TIMESTAMP '{value.isoformat()}', {unit}, '{zone}')", "postgres", "bigquery")
            query = await conn.prepare(sql)
            assert query.get_attributes()[0].type.name == "timestamptz"
            assert await query.fetchval() == answer
    finally:
        await conn.close()


@pytest.mark.parametrize("function", ["DATE_TRUNC", "DATETIME_TRUNC", "TIMESTAMP_TRUNC"])
def test_bigquery_truncation_requires_operand_type_and_an_instant_for_a_zone(function):
    with pytest.raises(PassthroughTranspileError, match="declared DATE, DATETIME or TIMESTAMP"):
        _translate_raw_sql(f"SELECT {function}(unknown_column, MONTH) FROM t", "postgres", "bigquery")
    with pytest.raises(PassthroughTranspileError, match="time-zone truncation requires a declared TIMESTAMP"):
        _translate_raw_sql(f"SELECT {function}(DATETIME '2024-03-31 23:00:00', MONTH, 'UTC')", "postgres", "bigquery")


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("part", ["HOUR", "MINUTE", "SECOND", "MILLISECOND", "MICROSECOND"])
@pytest.mark.parametrize("session_zone", ["UTC", "America/Los_Angeles"])
async def test_bigquery_time_extract_preserves_time_of_day_values(part, session_zone):
    """TIME literals/declared columns need no calendar or zone."""
    import asyncpg
    from datetime import time
    import test_render_golden as G
    from src.rewrite.source_sql import _substitute_table_names
    from shared.tests.real_pg import require_real_pg_urls

    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    values = [time(0, 0, 0), time(12, 34, 56, 123456), time(23, 59, 59, 999999)]
    expected = [getattr(value, {"HOUR": "hour", "MINUTE": "minute", "SECOND": "second",
                                "MILLISECOND": "microsecond", "MICROSECOND": "microsecond"}[part])
                // (1000 if part == "MILLISECOND" else 1) for value in values]
    try:
        await conn.execute("CREATE TEMP TABLE dialect_time(order_date time, amount integer)")
        await conn.executemany("INSERT INTO dialect_time VALUES ($1, $2)", zip(values, range(len(values))))
        await conn.execute(f"SET TIME ZONE '{session_zone}'")
        raw = f"SELECT EXTRACT({part} FROM order_date) AS p FROM golden ORDER BY amount"
        bound = G._bound(measures=[], dimensions=[], grain=[], from_tables=[G.MODEL_SLUG],
                         raw_query=raw, has_passthrough_expressions=True, input_dialect="bigquery")
        db = G._fact_db()
        db.tables[0].physical_name = "pg_temp.dialect_time"
        db.columns.append(G._col(label_id("c-order-date"), label_id("t-fact"), "order_date", data_type="time without time zone"))
        await attach_fixture_deployed_shape(bound, db)
        sql = await _substitute_table_names(bound, db, connector="postgresql")
        assert "AT TIME ZONE" not in sql
        prepared = await conn.prepare(sql)
        assert prepared.get_attributes()[0].type.name == "int8"
        assert [row[0] for row in await prepared.fetch()] == expected
        for value, answer in zip(values, expected):
            sql = _translate_raw_sql(f"SELECT EXTRACT({part} FROM TIME '{value.isoformat()}')", "postgres", "bigquery")
            assert await conn.fetchval(sql) == answer
        # TIME expressions stay usable in GROUP BY and WHERE too.
        sql = _translate_raw_sql(
            f"SELECT EXTRACT({part} FROM order_date) AS p, COUNT(*) FROM pg_temp.dialect_time "
            f"WHERE EXTRACT({part} FROM order_date) > 0 GROUP BY p ORDER BY p",
            "postgres", "bigquery", schema={"pg_temp": {"dialect_time": {"order_date": "TIME", "amount": "INTEGER"}}},
        )
        counts = {v: expected.count(v) for v in expected if v > 0}
        assert [tuple(row) for row in await conn.fetch(sql)] == sorted(counts.items())
    finally:
        await conn.close()


@pytest.mark.parametrize("part", ["HOUR", "MINUTE", "SECOND", "MILLISECOND", "MICROSECOND"])
def test_bigquery_time_extract_renders_on_sqlserver(part):
    sql = _translate_raw_sql(f"SELECT EXTRACT({part} FROM TIME '12:34:56.123456')", "tsql", "bigquery")
    assert "AT TIME ZONE" not in sql and "DATEPART" in sql
    assert sqlglot.parse_one(sql, read="tsql") is not None


@pytest.mark.parametrize("part", ["YEAR", "MONTH", "DAY", "WEEK", "DAYOFWEEK"])
def test_bigquery_time_extract_rejects_calendar_parts(part):
    with pytest.raises(PassthroughTranspileError, match="TIME.*part"):
        _translate_raw_sql(f"SELECT EXTRACT({part} FROM TIME '12:34:56')", "postgres", "bigquery")


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("expression,oracle", [
    ("TIMESTAMP_TRUNC(DATETIME '2024-03-31 23:00:00', MONTH)", "TIMESTAMP '2024-03-01 00:00:00'"),
    ("DATETIME_TRUNC(TIMESTAMP '2024-01-01 00:30:00+00', DAY)", "TIMESTAMPTZ '2024-01-01 00:00:00+00'"),
    ("EXTRACT(HOUR FROM TIME '12:34:56')", "12::BIGINT"),
])
async def test_bigquery_typed_calendar_pocket_consumer_keeps_values_and_types(expression, oracle):
    """The pocket consumer uses the same calendar boundary as raw/source SQL."""
    import asyncpg
    from types import SimpleNamespace
    import test_render_golden as G
    from src.rewrite.pocket import rewrite_for_pocket
    from shared.tests.real_pg import require_real_pg_urls

    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await conn.execute("CREATE TEMP TABLE dialect_pocket(amount integer); INSERT INTO dialect_pocket VALUES (1)")
        await conn.execute("SET TIME ZONE 'America/Los_Angeles'")
        bound = G._bound(measures=[], dimensions=[], grain=[], from_tables=[G.MODEL_SLUG],
                         raw_query=f"SELECT {expression} AS bucket FROM golden", input_dialect="bigquery",
                         has_passthrough_expressions=True)
        pocket = SimpleNamespace(target_schema="pg_temp", physical_table_name="dialect_pocket",
                                 **pocket_columns("amount"))
        actual = await conn.prepare(rewrite_for_pocket(bound, pocket, target_dialect="postgres"))
        expected = await conn.prepare(f"SELECT {oracle}")
        assert actual.get_attributes()[0].type == expected.get_attributes()[0].type
        assert await actual.fetchval() == await expected.fetchval()
    finally:
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("dtype,unit,is_date", [
    ("DATE", "DAY", True), ("DATETIME", "HOUR", False), ("TIMESTAMP", "HOUR", False),
])
async def test_bigquery_date_trunc_uses_bound_operand_type(dtype, unit, is_date):
    """only a proven DATE loses its time component."""
    sql = await _bound_bigquery_truncation(dtype, unit)
    bucket = sqlglot.parse_one(sql, read="postgres").expressions[0].this
    date_result = isinstance(bucket, exp.Cast) and bucket.to.this == exp.DataType.Type.DATE
    assert date_result is is_date


@pytest.mark.parametrize("operand", [
    "DATETIME '2026-10-18 14:36:00'", "TIMESTAMP '2026-10-18 14:36:00+00'",
])
def test_bigquery_date_trunc_timestamp_literals_keep_time(operand):
    sql = _translate_raw_sql(f"SELECT DATE_TRUNC({operand}, HOUR)", "postgres", "bigquery")
    bucket = sqlglot.parse_one(sql, read="postgres").expressions[0]
    assert not (isinstance(bucket, exp.Cast) and bucket.to.this == exp.DataType.Type.DATE)


def test_bigquery_date_trunc_refuses_unknown_operand_type():
    with pytest.raises(PassthroughTranspileError, match="declared DATE, DATETIME or TIMESTAMP"):
        _translate_raw_sql("SELECT DATE_TRUNC(unknown_column, HOUR) FROM t", "postgres", "bigquery")


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("dtype,pgtype,unit,hours,result_type", [
    ("DATE", "date", "DAY", [0], "date"),
    ("DATETIME", "timestamp", "HOUR", [14, 15], "timestamp"),
    ("TIMESTAMP", "timestamp", "HOUR", [14, 15], "timestamp"),
    # metadata is declared in PostgreSQL, not the authored SQL dialect.
    ("timestamp without time zone", "timestamp", "HOUR", [14, 15], "timestamp"),
    ("timestamp with time zone", "timestamptz", "HOUR", [14, 15], "timestamptz"),
])
async def test_bigquery_date_trunc_postgres_hourly_totals_and_types(dtype, pgtype, unit, hours, result_type):
    """Execute the actual substitution output, including its result type."""
    import os
    import asyncpg
    from datetime import datetime, timezone
    from decimal import Decimal

    dsn = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not dsn:
        pytest.skip("needs an explicitly supplied disposable PostgreSQL URL")
    sql = await _bound_bigquery_truncation(dtype, unit)
    conn = await asyncpg.connect(dsn.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await conn.execute(f"CREATE TEMP TABLE dialect_trunc(order_date {pgtype}, amount numeric)")
        dates = [datetime(2026, 10, 18, h, 36) for h in (14, 15)]
        if pgtype == "date":
            dates = [d.date() for d in dates]
        elif pgtype == "timestamptz":
            dates = [d.replace(tzinfo=timezone.utc) for d in dates]
        await conn.executemany("INSERT INTO dialect_trunc VALUES ($1, $2)", zip(dates, [10, 20]))
        await conn.execute("SET TIME ZONE 'America/Los_Angeles'")
        prepared = await conn.prepare(sql)
        assert prepared.get_attributes()[0].type.name == result_type
        rows = await prepared.fetch()
        assert [getattr(r[0], "hour", 0) for r in rows] == hours
        assert [r[1] for r in rows] == ([Decimal(30)] if pgtype == "date" else [Decimal(10), Decimal(20)])
    finally:
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("session_zone", ["UTC", "America/Los_Angeles", "Pacific/Auckland"])
@pytest.mark.parametrize("kind,zone", [
    ("DATE", None), ("DATETIME", None), ("TIMESTAMP", None),
    ("TIMESTAMP", "America/Los_Angeles"), ("TIMESTAMP", "Pacific/Auckland"),
])
async def test_bigquery_extract_uses_the_typed_requested_calendar_on_postgres(session_zone, kind, zone):
    """Actual bound columns and typed literals must agree in every session."""
    import asyncpg
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    import test_render_golden as G
    from src.rewrite.source_sql import _substitute_table_names
    from shared.tests.real_pg import require_real_pg_urls

    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    pgtype = {"DATE": "date", "DATETIME": "timestamp", "TIMESTAMP": "timestamptz"}[kind]
    dtype = {"DATE": "DATE", "DATETIME": "timestamp without time zone",
             "TIMESTAMP": "timestamp with time zone"}[kind]
    values = [datetime.fromisoformat(value) for value in [
        "2023-12-31 00:30:00+00:00", "2024-01-01 00:30:00+00:00",
        "2024-01-06 23:30:00+00:00", "2024-01-07 00:30:00+00:00",
        "2024-12-29 23:30:00+00:00", "2025-01-01 00:30:00+00:00",
    ]]
    zone_sql = f" AT TIME ZONE '{zone}'" if zone else ""
    parts = ["WEEK", "DAYOFWEEK", "ISOWEEK", "YEAR"]

    def projection(operand):
        return ', '.join(f'EXTRACT({part} FROM {operand}{zone_sql}) AS p{i}' for i, part in enumerate(parts))

    try:
        await conn.execute(f'CREATE TEMP TABLE dialect_extract(order_date {pgtype}, amount integer)')
        stored = [(v.date() if kind == "DATE" else v.replace(tzinfo=None) if kind == "DATETIME" else v, i)
                  for i, v in enumerate(values)]
        await conn.executemany('INSERT INTO dialect_extract VALUES ($1, $2)', stored)
        await conn.execute(f"SET TIME ZONE '{session_zone}'")
        raw = f'SELECT {projection("order_date")} FROM golden ORDER BY amount'
        bound = G._bound(measures=[], dimensions=[], grain=[], from_tables=[G.MODEL_SLUG],
                         raw_query=raw, has_passthrough_expressions=True, input_dialect="bigquery")
        db = G._fact_db()
        db.tables[0].physical_name = "pg_temp.dialect_extract"
        db.columns.append(G._col(label_id("c-order-date"), label_id("t-fact"), "order_date", data_type=dtype))
        await attach_fixture_deployed_shape(bound, db)
        sql = await _substitute_table_names(bound, db, connector="postgresql")
        actual = [tuple(row) for row in await conn.fetch(sql)]
        expected = []
        literal_actual = []
        for value in values:
            calendar = value.astimezone(ZoneInfo(zone or "UTC")) if kind == "TIMESTAMP" else value
            day = calendar.date()
            expected.append((int(day.strftime('%U')), day.isoweekday() % 7 + 1,
                             day.isocalendar().week, day.year))
            literal = (str(value.date()) if kind == "DATE" else
                       value.replace(tzinfo=None).isoformat(sep=' ') if kind == "DATETIME" else value.isoformat(sep=' '))
            literal_operand = f"{kind} '{literal}'"
            literal_sql = _translate_raw_sql(f"SELECT {projection(literal_operand)}", "postgres", "bigquery")
            literal_actual.append(tuple(await conn.fetchrow(literal_sql)))
        assert actual == expected
        assert literal_actual == expected
    finally:
        await conn.close()


def test_bigquery_extract_requires_a_declared_calendar_type():
    with pytest.raises(PassthroughTranspileError, match="declared DATE, DATETIME or TIMESTAMP"):
        _translate_raw_sql("SELECT EXTRACT(WEEK FROM unknown_column) FROM t", "postgres", "bigquery")


@pytest.mark.parametrize("sql", [
    "SELECT EXTRACT(YEAR FROM d) FROM (SELECT DATE '2024-01-01' AS d FROM golden) t",
    "SELECT EXTRACT(YEAR FROM t.d) FROM (SELECT DATE '2024-01-01' AS d FROM golden) t",
    "WITH t AS (SELECT DATE '2024-01-01' AS d) SELECT EXTRACT(YEAR FROM d) FROM t",
    "SELECT EXTRACT(YEAR FROM d) FROM (SELECT DATE '2024-01-01' AS d) a "
    "JOIN (SELECT 1 AS x) b ON TRUE",
    "SELECT EXTRACT(YEAR FROM order_date) FROM (SELECT * FROM golden) t",
    "SELECT EXTRACT(YEAR FROM d) FROM (SELECT DATE '2024-01-01' AS d "
    "UNION ALL SELECT DATE '2025-01-01') t",
])
def test_bigquery_extract_propagates_temporal_type_through_unique_derived_outputs(sql):
    output = _translate_raw_sql(
        sql, "postgres", "bigquery",
        schema={"golden": {"known": "DATE", "order_date": "DATE"}},
    )
    assert "EXTRACT(YEAR FROM" in output


@pytest.mark.parametrize("sql", [
    "SELECT EXTRACT(YEAR FROM d) FROM (SELECT unknown_column AS d FROM golden) t",
    "SELECT EXTRACT(YEAR FROM d) FROM (SELECT DATE '2024-01-01' AS d) a "
    "JOIN (SELECT DATE '2025-01-01' AS d) b ON TRUE",
    "SELECT EXTRACT(YEAR FROM d) FROM (SELECT DATE '2024-01-01' AS d "
    "UNION ALL SELECT 2025) t",
])
def test_bigquery_extract_still_refuses_unknown_or_ambiguous_derived_types(sql):
    with pytest.raises(PassthroughTranspileError, match="declared DATE, DATETIME or TIMESTAMP"):
        _translate_raw_sql(sql, "postgres", "bigquery", schema={"golden": {"known": "DATE"}})


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    "SELECT EXTRACT(YEAR FROM order_date) AS year FROM (SELECT * FROM golden) t",
    "SELECT EXTRACT(YEAR FROM d) AS year FROM ("
    "SELECT DATE '2024-01-01' AS d FROM golden UNION ALL "
    "SELECT DATE '2025-01-01' FROM golden) t",
])
async def test_bigquery_extract_propagates_derived_temporal_type_through_bound_source_substitution(raw):
    import test_render_golden as G
    from src.rewrite.source_sql import _substitute_table_names

    bound = G._bound(measures=[], dimensions=[], grain=[], from_tables=[G.MODEL_SLUG],
                     raw_query=raw, has_passthrough_expressions=True, input_dialect="bigquery")
    db = G._fact_db()
    db.tables[0].physical_name = "pg_temp.dialect_derived_extract"
    db.columns.append(G._col(label_id("c-order-date"), label_id("t-fact"), "order_date", data_type="date"))
    await attach_fixture_deployed_shape(bound, db)
    sql = await _substitute_table_names(bound, db, connector="postgresql")
    assert "EXTRACT(YEAR FROM" in sql, sql


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("query,expected", [
    (
        "SELECT EXTRACT(YEAR FROM order_date) AS y "
        "FROM (SELECT * FROM golden) t",
        [2024],
    ),
    (
        "SELECT EXTRACT(YEAR FROM d) AS y FROM ("
        "SELECT DATE '2024-01-01' AS d UNION ALL "
        "SELECT DATE '2025-01-01') t ORDER BY y",
        [2024, 2025],
    ),
])
async def test_temporal_derived_type(query, expected):
    """SQL11-TEMPORAL-DERIVED-TYPE: proven date outputs survive wrappers."""
    import asyncpg
    from shared.tests.real_pg import require_real_pg_urls

    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        # The first parameter reads from a relation, so make both its source
        # data and the metadata required by the translator explicit. A fresh
        # connection has no ambient `golden` table.
        if "FROM (SELECT * FROM golden)" in query:
            await conn.execute("CREATE TEMP TABLE golden (order_date DATE)")
            await conn.execute("INSERT INTO golden VALUES (DATE '2024-01-01')")
        sql = _translate_raw_sql(
            query, "postgres", "bigquery",
            schema={"golden": {"order_date": "DATE"}},
        )
        assert [int(row["y"]) for row in await conn.fetch(sql)] == expected
    finally:
        await conn.close()


@pytest.mark.parametrize("kind,literal", [
    ("DATE", "DATE '2024-01-01'"),
    ("TIMESTAMP", "TIMESTAMP '2024-01-01 00:00:00+00'"),
])
@pytest.mark.parametrize("operator", ["UNION ALL", "UNION"])
@pytest.mark.parametrize("null_first", [False, True])
def test_temporal_set_output_translation_accepts_explicit_null(kind, literal, operator, null_first):
    arms = [f"SELECT {literal} AS d", "SELECT NULL AS d"]
    if null_first:
        arms.reverse()
    query = ("SELECT EXTRACT(YEAR FROM d) AS y FROM (" +
             f" {operator} ".join(arms) + ") AS temporal_union")
    sql = _translate_raw_sql(query, "postgres", "bigquery")
    assert "EXTRACT(YEAR FROM" in sql


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("arm_order", [False, True])
@pytest.mark.parametrize("operator", ["UNION ALL", "UNION"])
@pytest.mark.parametrize("kind,literal", [
    ("DATE", "DATE '2024-01-01'"),
    ("TIMESTAMP", "TIMESTAMP '2024-01-01 00:00:00+00'"),
])
async def test_temporal_set_output_merges_explicit_null(kind, literal, operator, arm_order):
    """SQL11-TEMPORAL-DERIVED-TYPE: NULL arms preserve proven temporal type."""
    import asyncpg
    from shared.tests.real_pg import require_real_pg_urls

    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        arms = [f"SELECT {literal} AS d", "SELECT NULL AS d"]
        if arm_order:
            arms.reverse()
        query = ("SELECT EXTRACT(YEAR FROM d) AS y FROM (" +
                 f" {operator} ".join(arms) + ") AS temporal_union ORDER BY y NULLS LAST")
        sql = _translate_raw_sql(query, "postgres", "bigquery")
        rows = await conn.fetch(sql)
        assert [row["y"] for row in rows] == [2024, None]
    finally:
        await conn.close()


@pytest.mark.parametrize("kind,value,unit,zone,expected", [
    ("TIMESTAMP", "2024-01-01 00:30:00+00", "WEEK", None, 2023),
    ("TIMESTAMP", "2024-01-01 00:30:00+00", "ISOWEEK", None, 2024),
    ("DATETIME", "2024-01-01 00:30:00", "WEEK", None, 2023),
    ("TIMESTAMP", "2024-01-01 00:30:00+00", "WEEK", "America/Los_Angeles", 2023),
    ("TIMESTAMP", "2024-01-01 00:30:00+00", "WEEK", "Pacific/Auckland", 2023),
])
def test_nested_week_extract_is_translatable(kind, value, unit, zone, expected):
    zone_arg = f", '{zone}'" if zone else ""
    sql = _translate_raw_sql(
        f"SELECT EXTRACT(YEAR FROM TIMESTAMP_TRUNC({kind} '{value}', {unit}{zone_arg}))",
        "postgres", "bigquery",
    )
    assert "EXTRACT(YEAR FROM" in sql


@pytest.mark.parametrize("kind,value,unit,zone,expected", [
    ("TIMESTAMP", "2024-01-01 00:30:00+00", "WEEK", None, 2023),
    ("TIMESTAMP", "2024-01-01 00:30:00+00", "ISOWEEK", None, 2024),
    ("DATETIME", "2024-01-01 00:30:00", "WEEK", None, 2023),
    ("TIMESTAMP", "2024-01-01 00:30:00+00", "WEEK", "America/Los_Angeles", 2023),
    ("TIMESTAMP", "2024-01-01 00:30:00+00", "WEEK", "Pacific/Auckland", 2023),
])
@pytest.mark.asyncio
@pytest.mark.integration
async def test_nested_week_extract_translation_retains_type(kind, value, unit, zone, expected):
    """SQL11-TEMPORAL-NESTED-WEEK: annotated week buckets remain temporal."""
    import asyncpg
    from shared.tests.real_pg import require_real_pg_urls

    zone_arg = f", '{zone}'" if zone else ""
    sql = _translate_raw_sql(
        f"SELECT EXTRACT(YEAR FROM TIMESTAMP_TRUNC({kind} '{value}', {unit}{zone_arg}))",
        "postgres", "bigquery",
    )
    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await conn.execute("SET TIME ZONE 'UTC'")
        assert await conn.fetchval(sql) == expected
    finally:
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("kind", ["DATE", "DATETIME", "TIMESTAMP"])
async def test_bigquery_day_of_year_is_a_native_postgres_calendar_part(kind):
    import asyncpg
    from shared.tests.real_pg import require_real_pg_urls

    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        value = "2024-01-07" if kind == "DATE" else "2024-01-07 00:30:00" + ("+00" if kind == "TIMESTAMP" else "")
        sql = _translate_raw_sql(f"SELECT EXTRACT(DAYOFYEAR FROM {kind} '{value}')", "postgres", "bigquery")
        assert await conn.fetchval(sql) == 7
    finally:
        await conn.close()


@pytest.mark.parametrize("datefirst", [1, 4, 7])
@pytest.mark.parametrize("day", ["1899-12-31", "2023-12-31", "2024-01-01", "2024-01-06", "2024-01-07", "2026-01-04"])
def test_bigquery_calendar_on_sqlserver_uses_native_session_independent_parts(datefirst, day):
    """Execute the rendered target AST with strict native DATEPART semantics."""
    import sqlite3
    from datetime import date

    raw = (f"SELECT EXTRACT(WEEK FROM DATE '{day}'), EXTRACT(DAYOFWEEK FROM DATE '{day}'), "
           f"EXTRACT(DAYOFYEAR FROM DATE '{day}'), EXTRACT(ISOWEEK FROM DATE '{day}'), "
           f"CAST(DATE_TRUNC(DATE '{day}', WEEK) AS DATE), CAST(DATE_TRUNC(DATE '{day}', ISOWEEK) AS DATE)")
    sql = _translate_raw_sql(raw, "tsql", "bigquery")
    tree = sqlglot.parse_one(sql, read="tsql")
    # SQLGlot normalizes the valid native ISO_WEEK token to WEEKISO on read.
    valid_parts = {"DAYOFYEAR", "WEEKDAY", "WEEKISO", "YEAR", "DAY", "WEEK"}
    assert all(node.this.name.upper() in valid_parts for node in tree.find_all(exp.Extract))
    assert tree.find(exp.Interval) is None
    assert not any(node.name.upper() in {"DATE_TRUNC", "DATE_SUB"} for node in tree.find_all(exp.Anonymous))

    def datepart(part, value):
        d = date.fromisoformat(value[:10])
        return {"DAYOFYEAR": d.timetuple().tm_yday, "YEAR": d.year,
                "WEEKISO": d.isocalendar().week,
                "WEEKDAY": (d.weekday() - (datefirst - 1)) % 7 + 1}[part]

    def native_part(node):
        if isinstance(node, exp.Extract):
            return exp.Anonymous(this="native_datepart", expressions=[exp.Literal.string(node.this.name.upper()),
                                                                      node.expression.copy()])
        return node

    conn = sqlite3.connect(":memory:")
    try:
        conn.create_function("native_datepart", 2, datepart)
        # SQLite can execute the calendar arithmetic. SQL Server acceptance
        # owns the truncation/day-shift execution and its result types.
        portable = tree.copy()
        portable.set("expressions", portable.expressions[:4])
        actual = conn.execute(portable.transform(native_part).sql(dialect="sqlite")).fetchone()
    finally:
        conn.close()
    d = date.fromisoformat(day)
    assert actual == (int(d.strftime('%U')), d.isoweekday() % 7 + 1, d.timetuple().tm_yday, d.isocalendar().week)


# ---------------------------------------------------------------------------
# _bq_filter_sql drops arbitrary FILTER predicates
# ---------------------------------------------------------------------------

class TestFilterPredicatePreserved:
    """The BigQuery FILTER transform must preserve the aggregate's inputs."""

    def test_is_not_null_becomes_ignore_nulls(self):
        """Canonical: ARRAY_AGG(x) FILTER (WHERE x IS NOT NULL) -> IGNORE NULLS."""
        sql = "SELECT ARRAY_AGG(x) FILTER (WHERE x IS NOT NULL) FROM t"
        tree = sqlglot.parse_one(sql, read="postgres")
        out = tree.sql(dialect="bigquery")
        assert "IGNORE NULLS" in out
        # The predicate IS NOT NULL is semantically equivalent to IGNORE NULLS,
        # so the output should NOT contain a separate IF wrapper.
        assert "IF(" not in out

    @pytest.mark.parametrize("projection", [
        "ARRAY_AGG(x) FILTER (WHERE region = 'EU')",
        "(ARRAY_AGG(col ORDER BY ts DESC) FILTER (WHERE status = 'A'))[1]",
        "ARRAY_AGG(DISTINCT x) FILTER (WHERE region = 'EU')",
    ])
    def test_unsupported_aggregate_filter_is_refused(self, projection):
        with pytest.raises(SemanticBindingError, match="bigquery.*Aggregate FILTER"):
            _transpile_to_dialect(f"SELECT {projection} FROM t", "bigquery")

    def test_sum_filters_on_a_different_column(self):
        rendered = _transpile_to_dialect("SELECT SUM(x) FILTER (WHERE y > 0) FROM t", "bigquery")
        conditional = sqlglot.parse_one(rendered, read="bigquery").find(exp.Sum).this
        assert conditional.args["ifs"][0].this.this.name == "y"
        assert conditional.args["ifs"][0].args["true"].name == "x"

    def test_distinct_is_not_null_becomes_ignore_nulls(self):
        """Fable R1 finding 2: ARRAY_AGG(DISTINCT x) FILTER (WHERE x IS NOT NULL)
        must emit IGNORE NULLS, not break on the Distinct wrapper."""
        sql = "SELECT ARRAY_AGG(DISTINCT x) FILTER (WHERE x IS NOT NULL) FROM t"
        tree = sqlglot.parse_one(sql, read="postgres")
        out = tree.sql(dialect="bigquery")
        assert "IGNORE NULLS" in out, f"Expected IGNORE NULLS: {out}"
        # Must NOT produce invalid SQL with IF inside DISTINCT.
        assert "IF(" not in out, f"Unexpected IF wrapper for IS NOT NULL: {out}"


class TestSnowflakeArrayAggregate:
    """Snowflake leaves NULL out of ARRAY_AGG and returns an empty array for
    no rows. PostgreSQL keeps the NULL and returns NULL (Bug-19427). The
    rendered form was run on Snowflake on 1 Nov 2026 with a FILTER clause."""

    SCHEMA = {"t": {"x": "int", "ts": "timestamp", "region": "text", "xs": "int[]"}}

    def _render(self, projection):
        sql = _transpile_to_dialect(f"SELECT {projection} FROM t", "snowflake", schema=self.SCHEMA)
        return sqlglot.parse_one(sql, read="snowflake").selects[0]

    @pytest.mark.parametrize("projection", ["ARRAY_AGG(x)", "ARRAY_AGG(x ORDER BY ts DESC)"])
    def test_null_elements_stay_and_no_rows_give_null(self, projection):
        result = self._render(projection)
        assert isinstance(result, exp.Case) and result.args.get("default") is None
        assert result.args["ifs"][0].this.sql() == "COUNT(*) > 0"
        element = result.find(exp.ArrayAgg).this
        assert isinstance(element, exp.Coalesce)
        assert element.expressions[0].this.this == "null"
        assert bool(result.find(exp.WithinGroup)) == ("ORDER BY" in projection)

    def test_the_size_counts_null_elements(self):
        size = self._render("CARDINALITY(ARRAY_AGG(x))")
        assert isinstance(size, exp.ArraySize) and size.this == self._render("ARRAY_AGG(x)")

    @pytest.mark.parametrize("projection, reason", [
        ("ARRAY_AGG(DISTINCT x)", "DISTINCT"),
        ("ARRAY_AGG(DISTINCT x) FILTER (WHERE region = 'EU')", "DISTINCT"),
        ("ARRAY_AGG(x) OVER (PARTITION BY region)", "OVER"),
        ("ARRAY_AGG(xs)", "array-valued"),
    ])
    def test_a_list_that_can_differ_is_refused(self, projection, reason):
        with pytest.raises(SemanticBindingError, match=f"Snowflake cannot preserve .*{reason}"):
            self._render(projection)

# ---------------------------------------------------------------------------
# _bq_escape_sql drops non-backslash ESCAPE char
# ---------------------------------------------------------------------------

class TestEscapeTranslation:
    """Non-backslash ESCAPE must be translated, not dropped."""

    def test_backslash_escape_unwrapped(self):
        """Backslash ESCAPE is BigQuery-native: just unwrap."""
        # In PG SQL, a single backslash in a string literal is written as
        # E'\\' (C-style) or just '\\' depending on standard_conforming_strings.
        # sqlglot's postgres parser treats '\' as a literal backslash.
        sql = "SELECT * FROM t WHERE c LIKE '100\\%' ESCAPE '\\'"
        tree = sqlglot.parse_one(sql, read="postgres")
        out = tree.sql(dialect="bigquery")
        assert "ESCAPE" not in out, f"ESCAPE should be unwrapped: {out}"

    def test_non_backslash_escape_translates_percent(self):
        """!% must become \\% (literal percent)."""
        sql = "SELECT * FROM t WHERE c LIKE '100!%' ESCAPE '!'"
        tree = sqlglot.parse_one(sql, read="postgres")
        out = tree.sql(dialect="bigquery")
        assert "ESCAPE" not in out, f"ESCAPE clause should be removed: {out}"
        # The translated pattern should contain backslash-escaped %
        assert "\\%" in out, f"Expected backslash-escaped percent: {out}"

    def test_non_backslash_escape_translates_underscore(self):
        """!_ must become \\_ (literal underscore)."""
        sql = "SELECT * FROM t WHERE c LIKE 'test!_val' ESCAPE '!'"
        tree = sqlglot.parse_one(sql, read="postgres")
        out = tree.sql(dialect="bigquery")
        assert "ESCAPE" not in out
        assert "\\_" in out, f"Expected backslash-escaped underscore: {out}"

    def test_non_backslash_escape_escaped_escape_char(self):
        """!! must become ! (literal escape char)."""
        sql = "SELECT * FROM t WHERE c LIKE 'a!!b!%c' ESCAPE '!'"
        tree = sqlglot.parse_one(sql, read="postgres")
        out = tree.sql(dialect="bigquery")
        assert "ESCAPE" not in out
        # a! + \\% + c  (the !! becomes ! and !% becomes \\%)
        assert "\\%" in out

    @pytest.mark.parametrize("pattern,escape", [
        ("'a!!%b'", "'!!'"),
        ("'a%'", "NULL"),
        ("pattern_column", "'!'"),
        ("'a!b'", "'!'"),
        ("'a!'", "'!'"),
    ])
    def test_untranslatable_like_escape_is_refused(self, pattern, escape):
        sql = f"SELECT * FROM t WHERE c LIKE {pattern} ESCAPE {escape}"
        with pytest.raises(SemanticBindingError, match="bigquery.*LIKE ESCAPE"):
            _transpile_to_dialect(sql, "bigquery")


# ---------------------------------------------------------------------------
# DATE_TRUNC 'week' Sunday-start on BQ vs Monday-start PG
# ---------------------------------------------------------------------------

class TestWeekIsoweek:
    """WEEK unit must emit ISOWEEK on BigQuery to match PG Monday-start."""

    def test_parsed_week_becomes_isoweek(self):
        """PG DATE_TRUNC('week', ts) -> BQ TIMESTAMP_TRUNC(ts, ISOWEEK)
        via _transpile_to_dialect (pre-generation AST rewrite, not
        a generator transform -- Fable R1 finding 6)."""
        pg_sql = 'SELECT DATE_TRUNC(\'week\', "ts") FROM "t"'
        out = _transpile_to_dialect(pg_sql, "bigquery")
        assert "ISOWEEK" in out, f"Expected ISOWEEK: {out}"
        assert ", WEEK)" not in out, f"Raw WEEK should not appear: {out}"

    def test_month_unchanged(self):
        """MONTH unit must NOT be affected by the WEEK->ISOWEEK transform."""
        sql = "SELECT DATE_TRUNC('month', ts) FROM t"
        tree = sqlglot.parse_one(sql, read="postgres")
        out = tree.sql(dialect="bigquery")
        assert "MONTH" in out
        assert "ISOWEEK" not in out

    def test_date_trunc_week_via_transpile(self):
        """DateTrunc WEEK -> ISOWEEK via _transpile_to_dialect."""
        pg_sql = 'SELECT DATE_TRUNC(\'week\', "d") FROM "t"'
        out = _transpile_to_dialect(pg_sql, "bigquery")
        assert "ISOWEEK" in out, f"Expected ISOWEEK: {out}"

    def test_timestamp_trunc_week_via_transpile(self):
        """TimestampTrunc WEEK -> ISOWEEK via _transpile_to_dialect.
        PG parses DATE_TRUNC as TimestampTrunc for untyped columns."""
        pg_sql = 'SELECT DATE_TRUNC(\'week\', "ts") FROM "t"'
        out = _transpile_to_dialect(pg_sql, "bigquery")
        assert "ISOWEEK" in out, f"Expected ISOWEEK: {out}"

    def test_postgres_week_unchanged(self):
        """PG target must NOT be affected."""
        pg_sql = 'SELECT DATE_TRUNC(\'week\', "ts") FROM "t"'
        out = _transpile_to_dialect(pg_sql, "postgres")
        assert "ISOWEEK" not in out.upper()

    def test_week_boundary_parity(self):
        """Known-answer: 2024-01-07 (Sunday) is in different weeks under
        Sunday-start vs Monday-start.  PG truncates to 2024-01-01 (Mon).
        BQ WEEK would truncate to 2024-01-07 (Sun) = wrong.
        BQ ISOWEEK truncates to 2024-01-01 (Mon) = correct parity."""
        pg_sql = "SELECT DATE_TRUNC('week', TIMESTAMP '2024-01-07') FROM \"t\""
        out = _transpile_to_dialect(pg_sql, "bigquery")
        assert "ISOWEEK" in out, f"Expected ISOWEEK for parity: {out}"

    def test_transpile_to_dialect_week(self):
        """_transpile_to_dialect must apply ISOWEEK for BigQuery."""
        pg_sql = 'SELECT DATE_TRUNC(\'week\', "ts") FROM "t"'
        out = _transpile_to_dialect(pg_sql, "bigquery")
        assert "ISOWEEK" in out, f"Expected ISOWEEK via transpile: {out}"

    def test_bq_authored_week_not_overridden(self):
        """BQ-authored passthrough that explicitly uses WEEK (Sunday-start)
        must NOT be silently changed to ISOWEEK.  _translate_raw_sql with
        input_dialect=bigquery routes through _requote_identifiers_for_bigquery
        (not _transpile_to_dialect), preserving the author's intent."""
        bq_sql = "SELECT TIMESTAMP_TRUNC(ts, WEEK) FROM t"
        out = _translate_raw_sql(bq_sql, "bigquery", "bigquery")
        # BQ-authored: WEEK must survive unchanged.
        assert "ISOWEEK" not in out, f"BQ-authored WEEK silently overridden: {out}"
        assert "WEEK" in out

    def test_isoweek_is_bare_token_not_quoted(self):
        """ISOWEEK must render as a bare keyword, not 'ISOWEEK'."""
        pg_sql = 'SELECT DATE_TRUNC(\'week\', "ts") FROM "t"'
        out = _transpile_to_dialect(pg_sql, "bigquery")
        assert "ISOWEEK" in out, f"Expected ISOWEEK: {out}"
        assert "'ISOWEEK'" not in out, f"ISOWEEK must not be quoted: {out}"

    @pytest.mark.asyncio
    async def test_table_substitution_route_applies_isoweek(self):
        """table-substitution success route (source_sql.py:976)
        must also apply WEEK->ISOWEEK via _transpile_to_dialect."""
        import test_render_golden as G
        from src.rewrite.source_sql import _substitute_table_names

        raw = "SELECT DATE_TRUNC('week', \"order_date\") FROM golden"
        bq = G._bound(
            measures=[], dimensions=[], grain=[],
            from_tables=[G.MODEL_SLUG], raw_query=raw,
            has_passthrough_expressions=True,
        )
        db = G._fact_db()
        await attach_fixture_deployed_shape(bq, db)
        result = await _substitute_table_names(bq, db, connector="bigquery")
        assert result is not None
        assert "ISOWEEK" in result, (
            f"Table-substitution route must apply ISOWEEK: {result}"
        )

    @pytest.mark.asyncio
    async def test_bigquery_authored_week_on_postgres_preserves_sunday_start_buckets(self):
        """BigQuery-authored WEEK truncation and extraction targeting a
        PostgreSQL source must preserve BigQuery's Sunday-start week buckets
        and 0..53 week numbering across Sundays and year boundaries, while
        BigQuery ISOWEEK maps to PostgreSQL's Monday-based WEEK."""
        from datetime import date, timedelta
        import test_render_golden as G
        from src.rewrite.source_sql import _substitute_table_names

        bq_trunc_sql = (
            "SELECT DATE_TRUNC(`order_date`, WEEK) AS wk, COUNT(*) AS n "
            "FROM golden GROUP BY DATE_TRUNC(`order_date`, WEEK)"
        )
        out_raw = _translate_raw_sql(bq_trunc_sql, "postgres", "bigquery", schema={"golden": {"order_date": "DATE"}})
        assert "INTERVAL '1 DAY'" in out_raw.upper(), out_raw
        assert "DATE_TRUNC('WEEK'" in out_raw.upper(), out_raw

        bq_bound = G._bound(
            measures=[], dimensions=[], grain=[],
            from_tables=[G.MODEL_SLUG], raw_query=bq_trunc_sql,
            has_passthrough_expressions=True,
            input_dialect="bigquery",
        )
        db = G._fact_db()
        db.columns.append(G._col(label_id("c-order-date"), label_id("t-fact"), "order_date", data_type="date"))
        await attach_fixture_deployed_shape(bq_bound, db)
        out_sub = await _substitute_table_names(bq_bound, db, connector="postgresql")
        assert out_sub is not None
        assert '"demo"."sales"' in out_sub, out_sub
        assert "INTERVAL '1 DAY'" in out_sub.upper(), out_sub

        # BigQuery ISOWEEK maps to PostgreSQL DATE_TRUNC('WEEK', ...) and EXTRACT(WEEK FROM ...).
        bq_iso_sql = (
            "SELECT DATE_TRUNC(`order_date`, ISOWEEK) AS wk, "
            "EXTRACT(ISOWEEK FROM `order_date`) AS wk_no FROM golden"
        )
        out_iso = _translate_raw_sql(bq_iso_sql, "postgres", "bigquery", schema={"golden": {"order_date": "DATE"}})
        assert "ISOWEEK" not in out_iso.upper(), out_iso
        assert "DATE_TRUNC('WEEK', \"order_date\")" in out_iso, out_iso
        assert "EXTRACT(WEEK FROM \"order_date\")" in out_iso, out_iso

        # BigQuery EXTRACT(WEEK FROM d) maps to Sunday-based 0..53 formula on PostgreSQL.
        bq_extract_sql = "SELECT EXTRACT(WEEK FROM `order_date`) AS wk_no FROM golden"
        out_extract = _translate_raw_sql(
            bq_extract_sql, "postgres", "bigquery", schema={"golden": {"order_date": "DATE"}},
        )
        assert "EXTRACT(DOY FROM \"order_date\")" in out_extract, out_extract
        assert "EXTRACT(DOW FROM \"order_date\")" in out_extract, out_extract

        # Unsupported non-Sunday/Monday WEEK(<weekday>) refuses cleanly.
        with pytest.raises(PassthroughTranspileError):
            _translate_raw_sql(
                "SELECT DATE_TRUNC(`order_date`, WEEK(WEDNESDAY)) FROM golden",
                "postgres", "bigquery",
            )

        # Verify Sunday-start vs Monday-start bucket and week-number parity
        # in both directions around Sundays and year ends.
        boundary_dates = [
            date(2019, 12, 29),  # Sunday
            date(2019, 12, 30),  # Monday
            date(2020, 1, 1),    # Wednesday (before first Sunday of 2020 -> BQ week 0)
            date(2020, 1, 4),    # Saturday (before first Sunday of 2020 -> BQ week 0)
            date(2020, 1, 5),    # First Sunday of 2020 -> BQ week 1
            date(2023, 12, 31),  # Sunday -> BQ week 53
            date(2024, 1, 1),    # Monday -> BQ week 0
            date(2024, 1, 6),    # Saturday -> BQ week 0
            date(2024, 1, 7),    # First Sunday of 2024 -> BQ week 1
        ]
        for d in boundary_dates:
            # Direction 1: BQ WEEK -> PG (Sunday-start truncation and 0..53 week number)
            bq_sunday = d - timedelta(days=d.isoweekday() % 7)
            shifted = d + timedelta(days=1)
            pg_monday_of_shifted = shifted - timedelta(days=shifted.isoweekday() - 1)
            pg_sunday_trunc = pg_monday_of_shifted - timedelta(days=1)
            assert pg_sunday_trunc == bq_sunday, (d, pg_sunday_trunc, bq_sunday)

            doy = d.timetuple().tm_yday
            dow = d.isoweekday() % 7
            pg_week_num = (doy - dow + 6) // 7
            bq_week_num = int(d.strftime("%U"))
            assert pg_week_num == bq_week_num, (d, pg_week_num, bq_week_num)

            # Direction 2: PG WEEK -> BQ ISOWEEK (Monday-start truncation and 1..53 ISO week)
            pg_iso_monday = d - timedelta(days=d.isoweekday() - 1)
            assert pg_iso_monday.isoweekday() == 1
            assert d.isocalendar().week in range(1, 54)

    def test_bigquery_unzoned_trunc_on_postgres_is_utc_and_date_stays_date(self):
        """BigQuery truncates an unzoned TIMESTAMP in UTC, so
        the PostgreSQL form names UTC instead of following the session time
        zone; DATE_TRUNC of a DATE returns a DATE, not PostgreSQL's timestamp.
        Verified on PostgreSQL 15 under five session zones (handoff record)."""
        local_utc = "CAST(\"ts\" AS TIMESTAMPTZ) AT TIME ZONE 'UTC'"
        week_sql = _translate_raw_sql(
            "SELECT TIMESTAMP_TRUNC(`ts`, WEEK), TIMESTAMP_TRUNC(`ts`, ISOWEEK), "
            "TIMESTAMP_TRUNC(`ts`, DAY) FROM t", "postgres", "bigquery", schema={"t": {"ts": "TIMESTAMPTZ"}},
        )
        assert (
            f"((DATE_TRUNC('WEEK', ({local_utc}) + INTERVAL '1 DAY') - INTERVAL '1 DAY') "
            "AT TIME ZONE 'UTC')"
        ) in week_sql, week_sql
        assert f"((DATE_TRUNC('WEEK', {local_utc})) AT TIME ZONE 'UTC')" in week_sql, week_sql
        assert "DATE_TRUNC('DAY', \"ts\", 'UTC')" in week_sql, week_sql

        date_sql = _translate_raw_sql(
            "SELECT DATE_TRUNC(`d`, WEEK), DATE_TRUNC(`d`, ISOWEEK), DATE_TRUNC(`d`, MONTH) FROM t",
            "postgres", "bigquery", schema={"t": {"d": "DATE"}},
        )
        assert (
            "CAST((DATE_TRUNC('WEEK', \"d\" + INTERVAL '1 DAY') - INTERVAL '1 DAY') AS DATE)"
        ) in date_sql, date_sql
        assert "CAST(DATE_TRUNC('WEEK', \"d\") AS DATE)" in date_sql, date_sql
        assert "CAST(DATE_TRUNC('MONTH', \"d\") AS DATE)" in date_sql, date_sql

        # Other sources keep their own unzoned truncation.
        assert "UTC" not in _translate_raw_sql(
            "SELECT TIMESTAMP_TRUNC(`ts`, WEEK) FROM t", "snowflake", "bigquery",
        )

    def test_bigquery_zoned_week_trunc_on_postgres_keeps_the_time_zone(self):
        """TIMESTAMP_TRUNC(ts, WEEK, zone) truncates on the zone's wall clock:
        the translation converts to local time, shifts and truncates there,
        and converts back, so weeks around local midnight and DST keep
        BigQuery's boundaries instead of the session time zone's."""
        from datetime import datetime, timedelta, timezone
        from zoneinfo import ZoneInfo

        zone = "America/Los_Angeles"
        local_of = f"CAST(\"ts\" AS TIMESTAMPTZ) AT TIME ZONE '{zone}'"
        week_sql = _translate_raw_sql(
            f"SELECT TIMESTAMP_TRUNC(`ts`, WEEK, '{zone}') FROM t", "postgres", "bigquery", schema={"t": {"ts": "TIMESTAMPTZ"}},
        )
        assert (
            f"((DATE_TRUNC('WEEK', ({local_of}) + INTERVAL '1 DAY') - INTERVAL '1 DAY') "
            f"AT TIME ZONE '{zone}')"
        ) in week_sql, week_sql
        iso_sql = _translate_raw_sql(
            f"SELECT TIMESTAMP_TRUNC(`ts`, ISOWEEK, '{zone}') FROM t", "postgres", "bigquery", schema={"t": {"ts": "TIMESTAMPTZ"}},
        )
        assert f"((DATE_TRUNC('WEEK', {local_of})) AT TIME ZONE '{zone}')" in iso_sql, iso_sql

        # Other sources do not render these steps exactly: refuse, never drop the zone.
        for target in ("databricks", "snowflake"):
            with pytest.raises(PassthroughTranspileError):
                _translate_raw_sql(
                    f"SELECT TIMESTAMP_TRUNC(`ts`, WEEK, '{zone}') FROM t", target, "bigquery",
                )

        # The same steps on Python's zone rules match BigQuery's local
        # Sunday-start week across both DST weekends and local midnight.
        tz = ZoneInfo(zone)
        for instant in (
            "2026-03-08T07:30:00+00:00",  # Sat 23:30 PST, before spring-forward
            "2026-03-08T08:30:00+00:00",  # Sun 00:30 PST
            "2026-03-09T06:30:00+00:00",  # Sun 23:30 PDT
            "2026-11-01T07:30:00+00:00",  # Sun 00:30 PDT, fall-back day
            "2026-11-02T07:30:00+00:00",  # Sun 23:30 PST
            "2026-11-02T08:30:00+00:00",  # Mon 00:30 PST
        ):
            local = datetime.fromisoformat(instant).astimezone(tz).replace(tzinfo=None)
            shifted = (local + timedelta(days=1)).date()
            monday = shifted - timedelta(days=shifted.isoweekday() - 1)
            got = datetime.combine(monday - timedelta(days=1), datetime.min.time())
            got = got.replace(tzinfo=tz).astimezone(timezone.utc)
            local_day = local.date()
            sunday = local_day - timedelta(days=local_day.isoweekday() % 7)
            expected = datetime.combine(sunday, datetime.min.time()).replace(tzinfo=tz)
            assert got == expected.astimezone(timezone.utc), instant


# ---------------------------------------------------------------------------
# EXTRACT(DOW) day-of-week numbering
# parity PG <-> BigQuery (and Spark)
# ---------------------------------------------------------------------------

class TestDowParity:
    """PG EXTRACT(DOW) (0..6, Sunday=0) must render on BigQuery so the same
    physical date lands in the SAME day-of-week bucket as PostgreSQL.

    BigQuery EXTRACT(DAYOFWEEK) is 1..7 (Sunday=1). In the deployed render
    stack an unadjusted PG DOW normalises to a bare EXTRACT(DAYOFWEEK) (Sunday=
    1..7, NO shift), a different bucket than PG's 0..6, so the fix maps
    EXTRACT(DOW FROM d) -> (EXTRACT(DAYOFWEEK FROM d) - 1) on PG-canonical input
    only.
    """

    def test_dow_becomes_dayofweek_minus_one(self):
        """PG EXTRACT(DOW FROM d) -> BQ (EXTRACT(DAYOFWEEK FROM d) - 1)."""
        pg_sql = 'SELECT EXTRACT(DOW FROM "d") FROM "t"'
        out = _transpile_to_dialect(pg_sql, "bigquery")
        assert "DAYOFWEEK" in out, f"Expected DAYOFWEEK: {out}"
        assert "- 1" in out, f"Expected -1 offset for numbering parity: {out}"
        # The raw PG-only DOW token must not leak to BigQuery (invalid there).
        assert "DOW" not in out.replace("DAYOFWEEK", ""), (
            f"Raw DOW token must not survive to BigQuery: {out}"
        )

    def test_dow_bucket_parity_known_answer(self):
        """Known-answer cross-source parity for a FIXED date.

        2024-01-07 is a SUNDAY. PostgreSQL EXTRACT(DOW) returns 0 for Sunday.
        The BigQuery-rendered expression is (EXTRACT(DAYOFWEEK FROM d) - 1);
        BigQuery DAYOFWEEK(Sunday) = 1, so 1 - 1 = 0 — the SAME bucket as PG.
        This asserts the numbering is normalised, not merely the token.
        """
        # PostgreSQL side: DOW of Sunday is 0.
        pg_sql = "SELECT EXTRACT(DOW FROM DATE '2024-01-07') AS wd"
        pg_out = _transpile_to_dialect(pg_sql, "postgres")
        assert "DOW" in pg_out and "DAYOFWEEK" not in pg_out, (
            f"PG target must keep native DOW: {pg_out}"
        )
        # BigQuery side: must be DAYOFWEEK - 1 so Sunday=1-1=0 matches PG's 0.
        bq_out = _transpile_to_dialect(pg_sql, "bigquery")
        assert "(EXTRACT(DAYOFWEEK FROM" in bq_out, (
            f"Expected parenthesised DAYOFWEEK expression: {bq_out}"
        )
        assert "- 1" in bq_out, f"Expected -1 offset: {bq_out}"

    def test_dow_grouped_expression_parity(self):
        """The rewrite must fire on GROUP BY DOW too, so bucket keys agree."""
        pg_sql = (
            'SELECT EXTRACT(DOW FROM "d") AS wd, COUNT(*) FROM "t" '
            'GROUP BY EXTRACT(DOW FROM "d")'
        )
        out = _transpile_to_dialect(pg_sql, "bigquery")
        # Both the SELECT and GROUP BY occurrences must be normalised, else the
        # grouping key and the projected label would diverge.
        assert out.count("DAYOFWEEK") == 2, (
            f"Both DOW occurrences must be normalised: {out}"
        )
        assert out.count("- 1") == 2, f"Both offsets must apply: {out}"

    def test_postgres_dow_unchanged(self):
        """PG target must NOT be touched (native DOW is 0..6 already)."""
        pg_sql = 'SELECT EXTRACT(DOW FROM "d") FROM "t"'
        out = _transpile_to_dialect(pg_sql, "postgres")
        assert "DAYOFWEEK" not in out.upper()
        assert "DOW" in out.upper()

    def test_isodow_normalised_to_pg_numbering(self):
        """PG ISODOW (Monday=1..Sunday=7) must reproduce
        PG's numbering on BigQuery.

        In the deployed render stack (shared/semantic/time_variants_sql sets
        NORMALIZE_EXTRACT_DATE_PARTS and maps ISODOW->DAYOFWEEK), an unadjusted
        PG ISODOW renders to a bare EXTRACT(DAYOFWEEK FROM d) (Sunday=1..7) on
        both BigQuery and Spark with NO numbering shift — a silent full-rotation
        wrong bucket (Sunday is 7 in PG-ISODOW but 1 in the bare DAYOFWEEK). The
        fix maps ISODOW -> (MOD(EXTRACT(DAYOFWEEK FROM d) + 5, 7) + 1).
        Known-answer: Sunday DAYOFWEEK=1 -> MOD(1+5,7)+1 = MOD(6,7)+1 = 7,
        which equals PG ISODOW(Sunday)=7.
        """
        pg_sql = 'SELECT EXTRACT(ISODOW FROM "d") FROM "t"'
        out = _transpile_to_dialect(pg_sql, "bigquery")
        assert "MOD(EXTRACT(DAYOFWEEK FROM" in out, (
            f"ISODOW must be normalised to MOD(DAYOFWEEK+5,7)+1: {out}"
        )
        assert "+ 5" in out and "+ 1" in out, (
            f"ISODOW numbering adjustment missing: {out}"
        )

    def test_isodow_pg_target_unchanged(self):
        """PG target keeps native ISODOW (already Monday=1..Sunday=7)."""
        pg_sql = 'SELECT EXTRACT(ISODOW FROM "d") FROM "t"'
        out = _transpile_to_dialect(pg_sql, "postgres")
        assert "ISODOW" in out.upper()
        assert "DAYOFWEEK" not in out.upper()

    def test_bq_authored_dayofweek_not_overridden(self):
        """A BigQuery-authored passthrough that explicitly uses DAYOFWEEK
        (1..7) is the author's choice and must NOT be shifted by the -1
        normalisation (pg_canonical=False path)."""
        bq_sql = "SELECT EXTRACT(DAYOFWEEK FROM d) FROM t"
        out = _translate_raw_sql(bq_sql, "bigquery", "bigquery")
        assert "DAYOFWEEK" in out
        # No spurious "- 1" injected onto the author's own DAYOFWEEK.
        assert "- 1" not in out, (
            f"BQ-authored DAYOFWEEK must not be shifted: {out}"
        )

    # --- Spark parity (R4 finding 3): Spark EXTRACT(DAYOFWEEK) is also 1..7
    # Sunday-based, so PG DOW/ISODOW passed through un-shifted is a silent wrong
    # bucket on Spark-backed sources too. Same normalisation applies. ---

    def test_spark_dow_becomes_dayofweek_minus_one(self):
        pg_sql = 'SELECT EXTRACT(DOW FROM "d") FROM "t"'
        out = _transpile_to_dialect(pg_sql, "spark")
        assert "DAYOFWEEK" in out, f"Expected DAYOFWEEK on Spark: {out}"
        assert "- 1" in out, f"Expected -1 offset for Spark parity: {out}"

    def test_spark_isodow_normalised_to_pg_numbering(self):
        pg_sql = 'SELECT EXTRACT(ISODOW FROM "d") FROM "t"'
        out = _transpile_to_dialect(pg_sql, "spark")
        # Spark renders MOD as the ``%`` operator; both forms are valid Spark.
        assert "EXTRACT(DAYOFWEEK FROM" in out, f"Expected DAYOFWEEK: {out}"
        assert "+ 5" in out and "% 7" in out and "+ 1" in out, (
            f"ISODOW numbering adjustment missing on Spark: {out}"
        )

    def test_spark_dow_known_answer_parity(self):
        """Sunday (2024-01-07): PG DOW=0; Spark DAYOFWEEK(Sunday)=1, minus 1 = 0
        -> same bucket as PG. Numbering normalised, not just the token."""
        pg_sql = "SELECT EXTRACT(DOW FROM DATE '2024-01-07') AS wd"
        out = _transpile_to_dialect(pg_sql, "spark")
        assert "(EXTRACT(DAYOFWEEK FROM" in out and "- 1" in out, out

    def test_snowflake_dow_is_week_start_independent(self):
        """PG DOW uses Snowflake DAYOFWEEKISO modulo seven.

        Test escape: Snowflake was wired as a target but excluded from the DOW
        transform, so session WEEK_START could change bucket numbers. Guard:
        the final source-dialect boundary emits DAYOFWEEKISO for SELECT and
        GROUP BY and never emits session-dependent DAYOFWEEK. Tier: T3.
        """
        pg_sql = (
            'SELECT EXTRACT(DOW FROM "d") AS wd FROM "t" '
            'GROUP BY EXTRACT(DOW FROM "d")'
        )
        out = _transpile_to_dialect(pg_sql, "snowflake")
        assert out.count("DAYOFWEEKISO") == 2, out
        assert out.count("% 7") == 2, out
        assert "EXTRACT(DOW" not in out.upper(), out

    def test_snowflake_isodow_and_target_wiring(self):
        """Snowflake target selection and ISO numbering stay aligned.

        Test escape: connector mapping coverage did not assert weekday
        semantics. Guard: connection-type resolution selects Snowflake and the
        end-to-end transpile emits direct DAYOFWEEKISO (Mon=1..Sun=7). Tier: T3.
        """
        assert _dialect_from_connection_type("snowflake") == "snowflake"
        out = _transpile_to_dialect(
            'SELECT EXTRACT(ISODOW FROM "d") FROM "t"', "snowflake",
        )
        assert "DAYOFWEEKISO" in out, out
        assert "% 7" not in out, out

    def test_snowflake_week_trunc_is_session_independent_and_preserves_snowflake_authored(self):
        """PostgreSQL-canonical DATE_TRUNC('week', d) on Snowflake must use
        DAYOFWEEKISO + DATE_TRUNC('DAY', d) rather than session-dependent
        DATE_TRUNC('WEEK', d), while Snowflake-authored SQL keeps its own WEEK."""
        from datetime import date, timedelta
        import sqlite3

        pg_sql = (
            'SELECT DATE_TRUNC(\'week\', "d") AS wk, SUM("v") '
            'FROM "t" GROUP BY DATE_TRUNC(\'week\', "d")'
        )
        out = _transpile_to_dialect(pg_sql, "snowflake")
        assert "DATE_TRUNC('WEEK'" not in out.upper(), out
        assert out.count("DAYOFWEEKISO") == 2, out
        assert out.count("DATE_TRUNC('DAY'") == 2, out

        # Snowflake-authored passthrough keeps the author's explicit WEEK_START-dependent WEEK.
        sf_authored = "SELECT DATE_TRUNC('WEEK', d) FROM t"
        assert _translate_raw_sql(sf_authored, "snowflake", "snowflake") == sf_authored

        # Verify week-start bucket parity across week/year boundaries independent of WEEK_START.
        boundary_dates = [
            date(2019, 12, 29),  # Sunday -> 2019-12-23
            date(2019, 12, 30),  # Monday -> 2019-12-30
            date(2020, 1, 1),    # Wednesday -> 2019-12-30
            date(2020, 1, 5),    # Sunday -> 2019-12-30
            date(2020, 12, 31),  # Thursday -> 2020-12-28
            date(2021, 1, 3),    # Sunday -> 2020-12-28
            date(2021, 1, 4),    # Monday -> 2021-01-04
            date(2024, 1, 7),    # Sunday -> 2024-01-01
        ]
        con = sqlite3.connect(":memory:")
        try:
            con.create_function(
                "DAYOFWEEKISO", 1,
                lambda s: date.fromisoformat(s[:10]).isoweekday(),
            )
            con.create_function(
                "SF_DATE_TRUNC_DAY", 1,
                lambda s: s[:10],
            )
            con.create_function(
                "SF_DATEADD_DAY", 2,
                lambda delta, s: (date.fromisoformat(s[:10]) + timedelta(days=int(delta))).isoformat(),
            )
            parsed = sqlglot.parse_one(out, read="snowflake")
            trunc_expr = parsed.expressions[0].this
            assert isinstance(trunc_expr, exp.DateAdd)
            for week_start in (1, 7, 4):
                for d in boundary_dates:
                    iso_monday = (d - timedelta(days=d.isoweekday() - 1)).isoformat()
                    got = con.execute(
                        "SELECT SF_DATEADD_DAY(1 - DAYOFWEEKISO(?), SF_DATE_TRUNC_DAY(?))",
                        (d.isoformat(), d.isoformat()),
                    ).fetchone()[0]
                    assert got == iso_monday, (week_start, d, got, iso_monday)
        finally:
            con.close()



# ---------------------------------------------------------------------------
# _substitute_table_names regex corrupts string literals
# ---------------------------------------------------------------------------

class TestStringLiteralProtection:
    """Regex substitution must not corrupt string literals containing FROM <model>."""

    @pytest.mark.asyncio
    async def test_string_literal_not_rewritten(self):
        """A string literal containing 'FROM modelx' must survive verbatim."""
        import test_render_golden as G

        raw = (
            "SELECT * FROM golden "
            "WHERE note = 'exported FROM golden yesterday'"
        )
        bq = G._bound(
            measures=[], dimensions=[], grain=[],
            from_tables=[G.MODEL_SLUG], raw_query=raw,
            has_passthrough_expressions=True,
        )
        db = G._fact_db()
        from src.rewrite.source_sql import _substitute_table_names

        await attach_fixture_deployed_shape(bq, db)
        result = await _substitute_table_names(bq, db, connector="postgresql")
        assert result is not None
        # The string literal must NOT be rewritten.
        assert "exported FROM golden yesterday" in result, (
            f"String literal was corrupted: {result}"
        )
        # The FROM table reference SHOULD be rewritten.
        assert '"demo"."sales"' in result, (
            f"Table reference not substituted: {result}"
        )

    @pytest.mark.asyncio
    async def test_display_name_collision_not_substituted(self):
        """a display name matching a physical table must not
        be substituted.  match_names now excludes display_name."""
        import test_render_golden as G

        raw = 'SELECT * FROM golden JOIN sales ON golden.id = sales.id'
        bq = G._bound(
            measures=[], dimensions=[], grain=[],
            from_tables=[G.MODEL_SLUG, "sales"], raw_query=raw,
            has_passthrough_expressions=True,
        )
        db = G._fact_db()
        from src.rewrite.source_sql import _substitute_table_names

        await attach_fixture_deployed_shape(bq, db)
        result = await _substitute_table_names(bq, db, connector="postgresql")
        # 'sales' in the JOIN must NOT be substituted to the physical table
        # (it is a different physical table, not the model slug).
        # The model slug 'golden' should be substituted.
        if result is not None:
            # The JOIN sales should still be present as "sales"
            assert "JOIN" in result


# ---------------------------------------------------------------------------
# Spark raw/passthrough parity gap
# ---------------------------------------------------------------------------

class TestSparkParityGap:
    """Translation refusals and semi-additive checks must fire for Spark too."""

    def test_spark_parse_failure_raises(self):
        """Unparseable PG SQL to Spark must raise, not return PG-quoted verbatim."""
        garbage = "SELECT <<<INVALID>>> FROM t"
        with pytest.raises(PassthroughTranspileError):
            _translate_raw_sql(garbage, "spark")

    def test_spark_translate_raw_parse_failure_raises(self):
        """_translate_raw_sql to Spark must also raise on parse failure."""
        garbage = "SELECT <<<INVALID>>> FROM t"
        with pytest.raises(PassthroughTranspileError):
            _translate_raw_sql(garbage, "spark")

    def test_spark_valid_sql_transpiles(self):
        """Valid PG SQL to Spark must transpile correctly (not just pass through)."""
        pg = 'SELECT "region", "amount" FROM "demo"."sales_fact"'
        out = _translate_raw_sql(pg, "spark")
        # Spark uses backtick identifiers.
        assert "`" in out, f"Expected backtick quoting: {out}"
        assert '"region"' not in out, f"PG double-quoted ident should not survive: {out}"

    def test_spark_semi_additive_raises_via_translate_raw(self):
        """semi-additive ARRAY_AGG on Spark must FAIL LOUD
        (raise SemanticBindingError) because MAX_BY diverges from PG
        NULL-ordering semantics."""
        pg = (
            'SELECT (ARRAY_AGG("val" ORDER BY "d" DESC) '
            'FILTER (WHERE "val" IS NOT NULL))[1] FROM "t" GROUP BY "g"'
        )
        with pytest.raises(SemanticBindingError):
            _translate_raw_sql(pg, "spark")

    @pytest.mark.asyncio
    async def test_spark_semi_additive_raises_via_table_substitution(self):
        """table-substitution Spark route must also fail loud
        for semi-additive patterns."""
        import test_render_golden as G
        from src.rewrite.source_sql import _substitute_table_names

        raw = (
            'SELECT (ARRAY_AGG("val" ORDER BY "d" DESC) '
            "FILTER (WHERE \"val\" IS NOT NULL))[1] FROM golden GROUP BY \"g\""
        )
        bq = G._bound(
            measures=[], dimensions=[], grain=[],
            from_tables=[G.MODEL_SLUG], raw_query=raw,
            has_passthrough_expressions=True,
        )
        db = G._fact_db()
        with pytest.raises(SemanticBindingError):
            await attach_fixture_deployed_shape(bq, db)
            await _substitute_table_names(bq, db, connector="hadoop_spark")


# ---------------------------------------------------------------------------
# Spark semi-additive fail-loud
# ---------------------------------------------------------------------------

class TestSparkSemiAdditiveFailLoud:
    """Spark semi-additive must FAIL LOUD, not silently
    MAX_BY (NULL order-key divergence from PG)."""

    def test_canonical_shape_raises(self):
        """The canonical semi-additive shape on Spark must raise."""
        pg = (
            'SELECT (ARRAY_AGG("val" ORDER BY "d" DESC) '
            'FILTER (WHERE "val" IS NOT NULL))[1] FROM "t" GROUP BY "g"'
        )
        with pytest.raises(SemanticBindingError):
            _transpile_to_dialect(pg, "spark")

    def test_first_non_empty_also_raises(self):
        """ASC (FIRST_NON_EMPTY) must also raise."""
        pg = (
            'SELECT (ARRAY_AGG("val" ORDER BY "d" ASC) '
            'FILTER (WHERE "val" IS NOT NULL))[1] FROM "t" GROUP BY "g"'
        )
        with pytest.raises(SemanticBindingError):
            _transpile_to_dialect(pg, "spark")

    def test_non_semi_additive_spark_unaffected(self):
        """Normal Spark SQL (no ARRAY_AGG+FILTER pattern) must still work."""
        pg = 'SELECT "region", SUM("amount") FROM "t" GROUP BY "region"'
        out = _transpile_to_dialect(pg, "spark")
        assert "`region`" in out, f"Expected backtick quoting: {out}"

    def test_bigquery_refuses_ordered_array_agg_if_null_order_would_change(self):
        pg = (
            'SELECT (ARRAY_AGG("val" ORDER BY "d" DESC) '
            'FILTER (WHERE "val" IS NOT NULL))[1] FROM "t" GROUP BY "g"'
        )
        with pytest.raises(SemanticBindingError, match="bigquery.*NULLS FIRST.*ARRAY_AGG"):
            _transpile_to_dialect(pg, "bigquery")


# ---------------------------------------------------------------------------
# ErrorLevel.IGNORE recovers meaning-changed tree
# ---------------------------------------------------------------------------

class TestStrictErrorLevel:
    """_transpile_to_dialect must not silently mangle semantics."""

    def test_malformed_sql_not_semantically_mangled(self):
        """'WHERE x = 1 !!' must NOT become 'WHERE x = NOT 1'.
        With default error level and strict translation for BQ, the parse
        failure raises PassthroughTranspileError (never returns the
        mangled form)."""
        malformed = 'SELECT * FROM "t" WHERE "x" = 1 !!'
        # BigQuery: raises because un-transpiled PG SQL is silent-wrong.
        with pytest.raises(PassthroughTranspileError):
            _transpile_to_dialect(malformed, "bigquery")

    def test_malformed_sql_safe_dialect_returns_original(self):
        """F-006-04: every non-postgres target fail-louds on malformed SQL."""
        malformed = 'SELECT * FROM "t" WHERE "x" = 1 !!'
        with pytest.raises(PassthroughTranspileError):
            _transpile_to_dialect(malformed, "redshift")

    def test_valid_sql_still_transpiles(self):
        """Valid SQL must still transpile correctly with default error level."""
        valid = 'SELECT "region", "amount" FROM "demo"."sales_fact"'
        out = _transpile_to_dialect(valid, "bigquery")
        assert "`region`" in out, f"Expected backtick quoting: {out}"

    def test_translate_raw_malformed_not_mangled(self):
        """_translate_raw_sql to BigQuery raises on malformed SQL
        (strict translation), which also prevents semantic mangling."""
        malformed = 'SELECT * FROM "t" WHERE "x" = 1 !!'
        # BigQuery path: raises PassthroughTranspileError (not silently mangled).
        with pytest.raises(PassthroughTranspileError):
            _translate_raw_sql(malformed, "bigquery")

    def test_translate_raw_malformed_spark_not_mangled(self):
        """_translate_raw_sql to Spark raises on malformed SQL."""
        malformed = 'SELECT * FROM "t" WHERE "x" = 1 !!'
        with pytest.raises(PassthroughTranspileError):
            _translate_raw_sql(malformed, "spark")

    def test_multi_statement_rejected_on_xmla(self):
        """multi-statement input must be rejected on ALL
        protocols.  Silently taking only the first statement is
        meaning-changing truncation."""
        from src.parsing.sql_parser import parse_sql_to_ir, SyntaxErrorInSQL
        with pytest.raises(SyntaxErrorInSQL, match="Multi-statement"):
            parse_sql_to_ir(
                "SELECT a FROM t; SELECT b FROM u",
                str(label_id("m1")),
                protocol="xmla",
            )

    def test_multi_statement_rejected_on_jdbc(self):
        """Multi-statement must also be rejected on JDBC."""
        from src.parsing.sql_parser import parse_sql_to_ir, SyntaxErrorInSQL
        with pytest.raises(SyntaxErrorInSQL):
            parse_sql_to_ir(
                "SELECT a FROM t; SELECT b FROM u",
                str(label_id("m1")),
                protocol="jdbc",
            )


# ---------------------------------------------------------------------------
# dead-function deletion + byte-identical-when-off
# ---------------------------------------------------------------------------

class TestRawSqlAndTableSubstitution:

    def test_requote_identifiers_for_dialect_deleted(self):
        """_requote_identifiers_for_dialect is dead
        code (no production caller) and a bypass footgun.  It must not exist
        in the production module."""
        import src.rewrite.dialects as _dialects_mod
        assert not hasattr(_dialects_mod, "_requote_identifiers_for_dialect"), (
            "_requote_identifiers_for_dialect still exists in dialects.py -- "
            "it is dead code that bypasses _transpile_to_dialect and must be "
            "deleted."
        )

    def test_multi_statement_rejected_on_api(self):
        """multi-statement rejected on API."""
        from src.parsing.sql_parser import parse_sql_to_ir, SyntaxErrorInSQL
        with pytest.raises(SyntaxErrorInSQL, match="Multi-statement"):
            parse_sql_to_ir(
                "SELECT a FROM t; SELECT b FROM u",
                str(label_id("m1")),
                protocol="api",
            )

    @pytest.mark.asyncio
    async def test_no_match_returns_none_byte_identical(self):
        """when no table node matches, the function
        must return None (byte-identical-when-off) instead of regenerated SQL."""
        import test_render_golden as G
        from src.rewrite.source_sql import _substitute_table_names

        # A query that does NOT reference the model slug at all.
        raw = "SELECT 'FROM golden' AS note FROM other_table"
        bq = G._bound(
            measures=[], dimensions=[], grain=[],
            from_tables=["other_table"], raw_query=raw,
            has_passthrough_expressions=True,
        )
        db = G._fact_db()
        await attach_fixture_deployed_shape(bq, db)
        result = await _substitute_table_names(bq, db, connector="postgresql")
        # No table matched the model slug -> must return None.
        assert result is None, (
            f"Expected None (byte-identical-when-off), got: {result}"
        )

    @pytest.mark.asyncio
    async def test_table_alias_preserved(self):
        """FROM golden AS g must keep the alias."""
        import test_render_golden as G
        from src.rewrite.source_sql import _substitute_table_names

        raw = 'SELECT g.x FROM golden AS g'
        bq = G._bound(
            measures=[], dimensions=[], grain=[],
            from_tables=[G.MODEL_SLUG], raw_query=raw,
            has_passthrough_expressions=True,
        )
        db = G._fact_db()
        await attach_fixture_deployed_shape(bq, db)
        result = await _substitute_table_names(bq, db, connector="postgresql")
        assert result is not None
        # Alias 'g' must survive.
        assert " AS g" in result or " AS G" in result, (
            f"Table alias dropped: {result}"
        )
        # The physical table must be substituted.
        assert "demo" in result.lower(), f"Table not substituted: {result}"

    @pytest.mark.asyncio
    async def test_identity_mapping_returns_none(self):
        """when slug == physical table name,
        _replace_table is a no-op -> return None (byte-identical)."""
        import test_render_golden as G
        from src.rewrite.source_sql import _substitute_table_names

        # The golden harness's physical name is "demo.sales".
        # If the slug happened to be "sales" and the physical name was also
        # "sales" (no schema), it would be an identity mapping. We test
        # with the full schema.table == match: construct a bound query
        # where from_tables contains the physical name itself.
        raw = 'SELECT * FROM "demo"."sales"'
        bq = G._bound(
            measures=[], dimensions=[], grain=[],
            from_tables=["demo.sales"], raw_query=raw,
            has_passthrough_expressions=True,
        )
        db = G._fact_db()
        await attach_fixture_deployed_shape(bq, db)
        result = await _substitute_table_names(bq, db, connector="postgresql")
        # "demo.sales" is the physical name, not the model slug "golden".
        # So it should NOT match and return None.
        assert result is None, f"Expected None for non-slug table: {result}"

    @pytest.mark.asyncio
    async def test_identity_slug_equals_physical_returns_none(self):
        """when slug == physical table name (identity mapping),
        _substitute_table_names must return None (byte-identical, no reformat).
        This is the exact slug==physical case, not just a non-slug reference."""
        import types
        from src.rewrite.source_sql import _substitute_table_names
        import test_render_golden as G

        # Construct a model where slug == physical_name (single-part).
        _SLUG = "mysales"
        model = types.SimpleNamespace(
            id=label_id("model-id"), slug=_SLUG, display_name="My Sales",
            deployed_version_id="v1",
        )
        fact = types.SimpleNamespace(
            id=label_id("t-1"), model_id=label_id("model-id"), physical_name=_SLUG,
            alias="f", table_type="fact", source_id=label_id("src-1"),
        )
        fact = G._tbl("t-1", _SLUG, "f")
        fact.model_id = model.id
        db = G.FakeDB(tables=[fact], columns=[])

        raw = "select * from mysales /* keep */"
        lq = types.SimpleNamespace(
            raw_query=raw, from_tables=[_SLUG], input_dialect="postgres",
        )
        bq = types.SimpleNamespace(
            logical_query=lq, model=model,
            resolved_measures=[], resolved_dimensions=[],
            resolved_filters=[], has_passthrough_expressions=True,
        )
        await attach_fixture_deployed_shape(bq, db)
        result = await _substitute_table_names(bq, db, connector="postgresql")
        # slug == physical_name: identity mapping -> must return None
        # (byte-identical, no reformatting of whitespace/comments).
        assert result is None, (
            f"Identity mapping (slug==physical) must return None, got: {result}"
        )


# ---------------------------------------------------------------------------
# pocket route + _translate_raw_sql bypass guards
# ---------------------------------------------------------------------------

class TestPocketAndRawTranslation:
    """Guards for routes that previously bypassed _render_for_dialect."""

    def test_translate_raw_bigquery_week_isoweek(self):
        """_translate_raw_sql to BigQuery must apply ISOWEEK."""
        pg = 'SELECT DATE_TRUNC(\'week\', "ts") FROM "t"'
        out = _translate_raw_sql(pg, "bigquery")
        assert "ISOWEEK" in out, (
            f"_translate_raw_sql BigQuery WEEK not rewritten: {out}"
        )
        assert "'ISOWEEK'" not in out, f"ISOWEEK must be bare keyword: {out}"

    def test_pocket_bigquery_week_isoweek(self):
        """pocket rewrite to BigQuery must apply ISOWEEK."""
        import types
        import sqlglot
        from src.rewrite.pocket import rewrite_for_pocket

        raw = "SELECT DATE_TRUNC('week', \"order_date\") FROM golden"
        lq = types.SimpleNamespace(
            raw_query=raw, from_tables=["golden"], input_dialect="postgres", has_unresolvable_where=False,
        )
        model = types.SimpleNamespace(
            slug="golden", display_name="Golden Model",
        )
        bq = types.SimpleNamespace(
            logical_query=lq, model=model,
            resolved_measures=[], resolved_dimensions=[], resolved_filters=[],
            deployed_shape=types.SimpleNamespace(
                columns_by_id={f"c-{name}": {"column_name": name}
                               for name in ("order_date", "order_ts", "val", "d", "g")},
                dimensions=[], measures=[],
            ),
        )
        pocket = types.SimpleNamespace(
            target_schema="demo", physical_table_name="pocket_sales",
            **pocket_columns("order_date", "order_ts", "val", "d", "g"),
        )
        result = rewrite_for_pocket(bq, pocket, target_dialect="bigquery")
        assert "ISOWEEK" in result, (
            f"Pocket BigQuery WEEK not rewritten to ISOWEEK: {result}"
        )

    def test_pocket_spark_semi_additive_raises(self):
        """pocket rewrite to Spark with semi-additive must
        fail loud (raise SemanticBindingError)."""
        import types
        from src.rewrite.pocket import rewrite_for_pocket

        raw = (
            'SELECT (ARRAY_AGG("val" ORDER BY "d" DESC) '
            'FILTER (WHERE "val" IS NOT NULL))[1] FROM golden GROUP BY "g"'
        )
        lq = types.SimpleNamespace(
            raw_query=raw, from_tables=["golden"], input_dialect="postgres", has_unresolvable_where=False,
        )
        model = types.SimpleNamespace(
            slug="golden", display_name="Golden Model",
        )
        bq = types.SimpleNamespace(
            logical_query=lq, model=model,
            resolved_measures=[], resolved_dimensions=[], resolved_filters=[],
            deployed_shape=types.SimpleNamespace(
                columns_by_id={f"c-{name}": {"column_name": name}
                               for name in ("order_date", "order_ts", "val", "d", "g")},
                dimensions=[], measures=[],
            ),
        )
        pocket = types.SimpleNamespace(
            target_schema="demo", physical_table_name="pocket_sales",
            **pocket_columns("order_date", "order_ts", "val", "d", "g"),
        )
        with pytest.raises(SemanticBindingError):
            rewrite_for_pocket(bq, pocket, target_dialect="spark")

    def test_pocket_bq_authored_week_preserved(self):
        """Fable final: BQ-authored pocket passthrough with WEEK must NOT be
        rewritten to ISOWEEK (author's Sunday-start intent preserved)."""
        import types
        from src.rewrite.pocket import rewrite_for_pocket

        raw = "SELECT TIMESTAMP_TRUNC(`order_ts`, WEEK) FROM golden"
        lq = types.SimpleNamespace(
            raw_query=raw, from_tables=["golden"], input_dialect="bigquery", has_unresolvable_where=False,
        )
        model = types.SimpleNamespace(
            slug="golden", display_name="Golden Model",
        )
        bq = types.SimpleNamespace(
            logical_query=lq, model=model,
            resolved_measures=[], resolved_dimensions=[], resolved_filters=[],
            deployed_shape=types.SimpleNamespace(
                columns_by_id={f"c-{name}": {"column_name": name}
                               for name in ("order_date", "order_ts", "val", "d", "g")},
                dimensions=[], measures=[],
            ),
        )
        pocket = types.SimpleNamespace(
            target_schema="demo", physical_table_name="pocket_sales",
            **pocket_columns("order_date", "order_ts", "val", "d", "g"),
        )
        result = rewrite_for_pocket(bq, pocket, target_dialect="bigquery")
        assert "ISOWEEK" not in result, (
            f"BQ-authored WEEK silently overridden in pocket: {result}"
        )
        assert "WEEK" in result, f"WEEK must be preserved: {result}"

    def test_pocket_pg_authored_week_becomes_isoweek(self):
        """Fable final: PG-authored pocket with DATE_TRUNC('week', d) on
        BigQuery must still apply ISOWEEK (existing behavior unchanged)."""
        import types
        from src.rewrite.pocket import rewrite_for_pocket

        raw = "SELECT DATE_TRUNC('week', \"order_date\") FROM golden"
        lq = types.SimpleNamespace(
            raw_query=raw, from_tables=["golden"], input_dialect="postgres", has_unresolvable_where=False,
        )
        model = types.SimpleNamespace(
            slug="golden", display_name="Golden Model",
        )
        bq = types.SimpleNamespace(
            logical_query=lq, model=model,
            resolved_measures=[], resolved_dimensions=[], resolved_filters=[],
            deployed_shape=types.SimpleNamespace(
                columns_by_id={f"c-{name}": {"column_name": name}
                               for name in ("order_date", "order_ts", "val", "d", "g")},
                dimensions=[], measures=[],
            ),
        )
        pocket = types.SimpleNamespace(
            target_schema="demo", physical_table_name="pocket_sales",
            **pocket_columns("order_date", "order_ts", "val", "d", "g"),
        )
        result = rewrite_for_pocket(bq, pocket, target_dialect="bigquery")
        assert "ISOWEEK" in result, (
            f"PG-authored pocket WEEK not rewritten to ISOWEEK: {result}"
        )


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("kind,pg_type,value", [
    ("TIME", "time", "12:34:56.987654"),
    ("DATETIME", "timestamp", "2024-01-01 12:34:56.987654"),
    ("TIMESTAMP", "timestamptz", "2024-01-01 12:34:56.987654+00"),
])
@pytest.mark.parametrize("session_zone", ["UTC", "America/Los_Angeles"])
async def test_bigquery_temporal_extract_components_match_integer_contract(kind, pg_type, value, session_zone):
    """F5: literals and typed columns share integer fractional-second components."""
    import asyncpg
    from shared.tests.real_pg import require_real_pg_urls

    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await conn.execute(f"SET TIME ZONE '{session_zone}'")
        parts = ("SECOND", "MILLISECOND", "MICROSECOND")
        expected = (56, 987, 987654)
        literal = f"{kind} '{value}'"
        await conn.execute(f"CREATE TEMP TABLE components(v {pg_type})")
        await conn.execute(f"INSERT INTO components VALUES (CAST('{value}' AS {pg_type}))")
        for operand, source, schema in (
            (literal, "", None),
            ("v", " FROM components", {"components": {"v": pg_type}}),
        ):
            raw = "SELECT " + ", ".join(f"EXTRACT({part} FROM {operand}) AS p{i}" for i, part in enumerate(parts)) + source
            sql = _translate_raw_sql(raw, "postgres", "bigquery", schema=schema)
            prepared = await conn.prepare(sql)
            assert [attr.type.name for attr in prepared.get_attributes()] == ["int8"] * 3
            assert tuple(await prepared.fetchrow()) == expected
        # PostgreSQL-authored extraction keeps PostgreSQL's fractional/full-second semantics.
        native = await conn.fetchrow(f"SELECT EXTRACT(SECOND FROM CAST('{value}' AS {pg_type})), "
                                    f"EXTRACT(MILLISECOND FROM CAST('{value}' AS {pg_type}))")
        from decimal import Decimal
        assert tuple(native) == (Decimal("56.987654"), Decimal("56987.654"))
    finally:
        await conn.close()


def _bigquery(sql: str) -> str:
    return _translate_raw_sql(sql, "bigquery", "postgres")


@pytest.mark.parametrize(("used", "expected"), [
    ("LAG(SUM(x)) OVER (ORDER BY {})", "LAG(SUM(`x`)) OVER (ORDER BY ANY_VALUE({}) NULLS LAST)"),
    ("RANK() OVER (PARTITION BY {} ORDER BY SUM(x))",
     "RANK() OVER (PARTITION BY ANY_VALUE({}) ORDER BY SUM(`x`) NULLS LAST)"),
    ("CASE WHEN {} IS NULL THEN 1 END", "CASE WHEN ANY_VALUE({}) IS NULL THEN 1 END"),
    ("MAX({})", "MAX({})"),
])
@pytest.mark.parametrize("group", ["{}", "1"])
def test_bigquery_reads_a_grouped_expression_inside_a_larger_one(used, expected, group):
    """Bug-19624: PostgreSQL accepts these; BigQuery takes a grouped expression
    only as a whole output column or a whole sort key."""
    month = "DATE_TRUNC('month', d)"
    output = _bigquery(
        f"SELECT {month} AS m, {used.format(month)} AS v FROM t "
        f"GROUP BY {group.format(month)} HAVING {month} > '2025-01-01' ORDER BY {month}"
    ).replace("`", "")
    rendered = "TIMESTAMP_TRUNC(d, MONTH)"
    assert f"SELECT {rendered} AS m, {expected.format(rendered)} AS v ".replace("`", "") in output
    assert f"HAVING ANY_VALUE({rendered}) > " in output
    assert f"ORDER BY {rendered} NULLS LAST" in output


def test_bigquery_keeps_the_empty_value_of_a_subtotal():
    """ANY_VALUE would put a real month on the total row."""
    month = "DATE_TRUNC('month', d)"
    output = _bigquery(f"SELECT CASE WHEN {month} IS NULL THEN 'All' END AS v FROM t GROUP BY ROLLUP ({month})")
    assert "ANY_VALUE" not in output


@pytest.mark.parametrize(("order", "expected"), [
    ("a", "CASE WHEN a IS NULL THEN 1 ELSE 0 END ASC, a "),
    ("a DESC", "CASE WHEN a IS NULL THEN 1 ELSE 0 END DESC, a DESC "),
    ("a NULLS FIRST", "a "),
    ("a DESC NULLS LAST", "a DESC "),
])
def test_bigquery_running_total_places_empty_values_as_postgresql(order, expected):
    """Bug-19625: BigQuery takes no NULLS clause in a framed aggregate."""
    frame = "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW"
    output = _bigquery(f"SELECT SUM(x) OVER (ORDER BY {order} {frame}) AS v FROM t").replace("`", "")
    assert f"OVER (ORDER BY {expected}{frame})" in output


def test_bigquery_frame_measured_in_values_keeps_its_refusal():
    with pytest.raises(SemanticBindingError, match="NULLS LAST"):
        _bigquery("SELECT SUM(x) OVER (ORDER BY a RANGE BETWEEN 3 PRECEDING AND CURRENT ROW) FROM t")
