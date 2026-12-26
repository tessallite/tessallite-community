"""Bug-11038: what PostgreSQL makes of each KPI date expression.

Every function and constant of the owner's list is compiled by the KPI rule
and executed on PostgreSQL in the same statement as the owner's own spelling
of it. Both sides are read by the same statement in the same transaction, so
they must be equal; PostgreSQL is the oracle. The two clock functions move
while a statement runs and are compared within a margin.

The last test runs the predicates a KPI definition compiles to over rows
dated relative to today, and counts the rows a person would count by hand.

Skipped unless ``TESSALLITE_VERSIONING_DB_URL`` points at a reachable Postgres.
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from src.kpi_business_builder import compile_business_definition
from src.kpi_date_expression import compile_kpi_date_expression

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not _DB_URL, reason="TESSALLITE_VERSIONING_DB_URL is not set"),
]

# (owner's item, what a modeller writes, the same thing in PostgreSQL's own words)
EQUAL_TO_POSTGRES = [
    ("now()", "now()", "now()"),
    ("CURRENT_TIMESTAMP", "CURRENT_TIMESTAMP", "CURRENT_TIMESTAMP"),
    ("transaction_timestamp()", "transaction_timestamp()", "transaction_timestamp()"),
    ("CURRENT_DATE", "CURRENT_DATE", "CURRENT_DATE"),
    ("CURRENT_TIME", "CURRENT_TIME", "CURRENT_TIME"),
    ("LOCALTIMESTAMP", "LOCALTIMESTAMP", "LOCALTIMESTAMP"),
    ("LOCALTIME", "LOCALTIME", "LOCALTIME"),
    ("statement_timestamp()", "statement_timestamp()", "statement_timestamp()"),
    ("'today'", "'today'", "CAST('today' AS DATE)"),
    ("'tomorrow'", "'tomorrow'", "CAST('tomorrow' AS DATE)"),
    ("'yesterday'", "'yesterday'", "CAST('yesterday' AS DATE)"),
    ("'now'", "'now'", "CAST('now' AS TIMESTAMPTZ)"),
    ("'today' with a cast", "CAST('today' AS TIMESTAMP)", "CAST('today' AS TIMESTAMP)"),
    ("EXTRACT()", "EXTRACT(QUARTER FROM CURRENT_DATE)", "EXTRACT(QUARTER FROM CURRENT_DATE)"),
    ("date_part()", "date_part('year', now())", "date_part('year', now())"),
    ("DATE_TRUNC()", "DATE_TRUNC('month', CURRENT_DATE)", "DATE_TRUNC('month', CURRENT_DATE)"),
    ("age()", "age(CURRENT_DATE, DATE '2024-02-29')", "age(CURRENT_DATE, DATE '2024-02-29')"),
    ("age() of one date", "age(TIMESTAMP '2024-02-29')", "age(TIMESTAMP '2024-02-29')"),
    ("interval arithmetic", "DATE_TRUNC('quarter', now()) - INTERVAL '3 months'",
     "DATE_TRUNC('quarter', now()) - INTERVAL '3 months'"),
]
# (owner's item, what a modeller writes): the clock moves while the statement runs
CLOCK = [
    ("clock_timestamp()", "clock_timestamp()"),
    ("timeofday()", "CAST(timeofday() AS TIMESTAMPTZ)"),
]


async def _one_row(sql: str) -> dict:
    engine = create_async_engine(_DB_URL, future=True)
    try:
        async with engine.connect() as connection:
            return dict((await connection.execute(text(sql))).mappings().one())
    finally:
        await engine.dispose()


def _record(rows: list[dict]) -> None:
    """Keep the executed table when a run asks for it (the plan quotes it)."""
    target = os.environ.get("TESSALLITE_KPI_DATE_TABLE_OUT")
    if target:
        path = Path(target)
        known = json.loads(path.read_text()) if path.exists() else []
        path.write_text(json.dumps(known + rows, indent=1, default=str))


async def test_each_listed_function_gives_what_postgresql_gives():
    selected = ", ".join(
        f"({compile_kpi_date_expression(written)}) AS got_{index}, "
        f"({reference}) AS want_{index}, "
        f"CAST(pg_typeof({compile_kpi_date_expression(written)}) AS TEXT) AS type_{index}"
        for index, (_item, written, reference) in enumerate(EQUAL_TO_POSTGRES)
    )
    row = await _one_row(f"SELECT {selected}")
    table = []
    for index, (item, written, _reference) in enumerate(EQUAL_TO_POSTGRES):
        got, want = row[f"got_{index}"], row[f"want_{index}"]
        table.append({
            "item": item, "written": written,
            "carried": compile_kpi_date_expression(written),
            "type": row[f"type_{index}"], "result": got, "postgresql": want,
        })
        assert got is not None and got == want, (item, got, want)
    _record(table)


async def test_the_clock_functions_run_and_read_the_clock():
    selected = ", ".join(
        f"ABS(EXTRACT(EPOCH FROM (({compile_kpi_date_expression(written)}) - clock_timestamp()))) AS gap_{index}"
        for index, (_item, written) in enumerate(CLOCK)
    )
    row = await _one_row(f"SELECT {selected}")
    table = []
    for index, (item, written) in enumerate(CLOCK):
        table.append({
            "item": item, "written": written,
            "carried": compile_kpi_date_expression(written),
            "result": f"within {float(row[f'gap_{index}']):.3f} s of the clock",
        })
        assert float(row[f"gap_{index}"]) < 5.0, item
    _record(table)


async def test_the_predicates_of_a_definition_keep_the_rows_a_person_would_count():
    measure, day, year = (str(uuid.uuid4()) for _ in range(3))
    names = {day: "order_date", year: "order_year"}
    definition = {
        "builder": "business_kpi", "version": 1,
        "formula": {"type": "single_measure", "measure_id": measure},
        "time_window": {
            "dimension_id": day, "preset": "custom_range",
            "start": "CURRENT_DATE - INTERVAL '30 days'", "end": "'today'",
        },
        "filters": [{
            "dimension_id": year, "operator": "eq", "mode": "expression",
            "values": ["EXTRACT(YEAR FROM CURRENT_DATE - INTERVAL '10 days')"],
        }],
    }
    compiled = compile_business_definition(
        definition, {measure: "amount"}, names, {day: "order_date"},
    )
    # Include the last hour of the final day and exclude midnight tomorrow.
    rows = (
        "SELECT d AS order_date, EXTRACT(YEAR FROM d) AS order_year, amount FROM (VALUES "
        "(CURRENT_DATE - 40, 1), (CURRENT_DATE - 10, 10), "
        "(CURRENT_DATE + INTERVAL '23 hours', 100), "
        "(CURRENT_DATE + 1, 1000)) AS v(d, amount)"
    )
    window = " AND ".join(compiled.time_window_predicates)
    by_window = await _one_row(f"SELECT SUM(amount) AS total FROM ({rows}) AS m WHERE {window}")
    assert by_window["total"] == 110

    both = await _one_row(
        f"SELECT SUM(amount) AS total FROM ({rows}) AS m WHERE {compiled.where_clause}"
    )
    by_hand = await _one_row(
        f"SELECT SUM(amount) AS total FROM ({rows}) AS m WHERE order_date >= CURRENT_DATE - 30 "
        "AND order_date < CURRENT_DATE + 1 "
        "AND EXTRACT(YEAR FROM order_date) = EXTRACT(YEAR FROM CURRENT_DATE - 10)"
    )
    assert both["total"] == by_hand["total"] and both["total"] is not None
