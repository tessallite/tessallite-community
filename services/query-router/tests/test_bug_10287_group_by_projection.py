"""Bug-10287: a GROUP BY dimension missing from the SELECT list is not projected.

``SELECT COUNT(1) FROM modely GROUP BY channel_name`` returned two columns
(count and channel_name); PostgreSQL returns one. The JDBC gateway, which
describes the statement from the SQL the client sent, then refused the result
("described 1 column(s) but the result carries 2").

Test escape: source-render goldens always SELECTed their GROUP BY dimensions.
Guard: the rendered source SQL, executed on SQLite, returns exactly the SELECT
list with one row per distinct grain combination and the same counts as a
hand-written COUNT over the rows; a selected dimension is still projected; a
query with no SQL SELECT list (structured caller) still projects its grain.
Tier: T2 (result shape across the query-router / gateway contract).
"""
from __future__ import annotations

import sqlite3

import pytest
import sqlglot

from src.rewrite.source_sql import rewrite_for_source
from test_render_golden import (
    _attach_deployed_shape,
    _bound,
    _dim,
    _fact_db,
    _meas,
    _se,
)
from label_ids import label_id

pytestmark = pytest.mark.unit

_ROWS = [("EMEA", 1.0, 1), ("EMEA", 2.0, 1), ("APAC", 3.0, 1), ("AMER", 4.0, 1)]


def _run(sql: str) -> tuple[list[str], list[tuple]]:
    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH DATABASE ':memory:' AS demo")
    conn.execute('CREATE TABLE demo.sales ("region" TEXT, "amount" REAL, "qty" INTEGER)')
    conn.executemany("INSERT INTO demo.sales VALUES (?, ?, ?)", _ROWS)
    cur = conn.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0])
    return [d[0] for d in cur.description], cur.fetchall()


@pytest.mark.asyncio
async def test_count_grouped_by_unselected_dimension_projects_only_the_count():
    region = _dim("region", source_column_id=label_id("c-region"))
    rc = _meas("__row_count", default_agg="count")
    bq = _bound(
        measures=[rc], dimensions=[region], grain=["region"], from_tables=["sales"],
        raw_query="SELECT COUNT(1) FROM sales GROUP BY region",
        select_expressions=[
            _se("COUNT(1)", classification="literal", agg_function="count",
                inner_literal="1"),
        ],
    )
    db = _fact_db(dimensions=[region], measures=[rc])
    _attach_deployed_shape(bq, db)
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    columns, rows = _run(sql)
    assert len(columns) == 1
    # One row per distinct region; counts match COUNT over the source rows.
    assert sorted(r[0] for r in rows) == [1, 1, 2]


@pytest.mark.asyncio
async def test_selected_dimension_is_still_projected():
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region], grain=["region"],
        raw_query="SELECT region, SUM(amount) FROM sales GROUP BY region",
        select_expressions=[
            _se("region", classification="passthrough", inner_column="region"),
            _se("SUM(amount)", classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    db = _fact_db(dimensions=[region], measures=[amount])
    _attach_deployed_shape(bq, db)
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    columns, rows = _run(sql)
    assert len(columns) == 2
    assert dict(rows) == {"EMEA": 3.0, "APAC": 3.0, "AMER": 4.0}


@pytest.mark.asyncio
async def test_structured_query_without_select_list_projects_its_grain():
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(measures=[amount], dimensions=[region], grain=["region"])
    db = _fact_db(dimensions=[region], measures=[amount])
    _attach_deployed_shape(bq, db)
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    columns, _rows = _run(sql)
    assert len(columns) == 2


@pytest.mark.parametrize("select_sql,expected_columns,dimension_name", [
    ("region, region, SUM(amount) AS total", ["region", "region", "total"], "region"),
    ("region AS first, SUM(amount) AS total, region AS last", ["first", "total", "last"], "region"),
    ("SUM(amount) AS total, region, region", ["total", "region", "region"], "region"),
    ('"Geo.Region", "Geo.Region", SUM(amount) AS total', ["Geo.Region", "Geo.Region", "total"], "Geo.Region"),
])
@pytest.mark.asyncio
async def test_dimension_occurrences_preserve_positions_and_values(select_sql, expected_columns, dimension_name):
    from src.parsing.sql_parser import parse_sql_to_ir
    region = _dim(dimension_name, source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(measures=[amount], dimensions=[region], grain=["region"])
    bq.logical_query = parse_sql_to_ir(
        f'SELECT {select_sql} FROM sales GROUP BY "{dimension_name}"', str(bq.model.id),
    )
    db = _fact_db(dimensions=[region], measures=[amount])
    _attach_deployed_shape(bq, db)
    columns, rows = _run(await rewrite_for_source(bq, db, target_dialect="postgres"))
    assert columns == expected_columns
    dim_positions = [i for i, name in enumerate(expected_columns) if name != "total"]
    total_position = expected_columns.index("total")
    assert {row[dim_positions[0]]: row[total_position] for row in rows} == {
        "EMEA": 3.0, "APAC": 3.0, "AMER": 4.0,
    }
    assert all(row[dim_positions[0]] == row[dim_positions[1]] for row in rows)
