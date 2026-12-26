"""Bug-10286: a passthrough statement binds model fields through the model.

``SELECT sum(1) FROM modely GROUP BY channel_name`` and
``SELECT count(1) FROM (SELECT 1 FROM modely GROUP BY channel_name) t`` were
served by swapping the model name for the fact table; ``channel_name`` lives on
a joined dimension table, so the source failed ("column does not exist").

Test escape: passthrough goldens only referenced fact-table columns.
Guard: the rendered SQL executes on SQLite against the fact and joined
dimension tables, and the count of distinct grain combinations equals the
count computed by hand from the joined rows; a statement over anchor columns
keeps the historical anchor substitution; a calculated measure inside a
subquery is refused with a clear message.
Tier: T3 (the passthrough route of the read path).
"""
from __future__ import annotations

import sqlite3
import types
from unittest.mock import AsyncMock, patch

import pytest
import sqlglot
from fastapi import HTTPException

from src.api import routes
from src.ir.logical_query import SemanticBindingError, UnsupportedSQL
from src.rewrite.model_relation import complex_statement_fields, referenced_model_fields
from src.rewrite.source_sql import rewrite_for_source
from test_render_golden import (
    FakeDB,
    _attach_deployed_shape,
    _bound,
    _col,
    _dim,
    _join_db,
    _meas,
    _tbl,
    _uda,
    MODEL_ID,
)
from label_ids import label_id

pytestmark = pytest.mark.unit

_FACT = [(1, 10.0, "r1"), (1, 5.0, "r1"), (2, 7.0, "r2"), (3, 1.0, "r3"), (3, 2.0, "r3")]
_COUNTRY = [(1, "UK"), (2, "FR"), (3, "UK")]


def _run(sql: str, *, include_columns: bool = False, with_years: bool = False, fact_rows=_FACT):
    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH DATABASE ':memory:' AS demo")
    conn.execute(
        'CREATE TABLE demo.sales ("country_id" INTEGER, "amount" REAL, "region" TEXT, "qty" INTEGER)'
    )
    conn.execute('CREATE TABLE demo.country ("id" INTEGER, "country_name" TEXT, "fiscal_period" TEXT)')
    conn.executemany("INSERT INTO demo.sales VALUES (?, ?, ?, 1)", fact_rows)
    conn.executemany("INSERT INTO demo.country VALUES (?, ?, 'P1')", _COUNTRY)
    if with_years:
        conn.execute("ALTER TABLE demo.sales ADD COLUMN year INTEGER")
        conn.execute("ALTER TABLE demo.country ADD COLUMN year INTEGER")
        conn.execute("UPDATE demo.sales SET year = 3 - country_id")
        conn.execute("UPDATE demo.country SET year = id")
    cursor = conn.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0])
    rows = cursor.fetchall()
    if include_columns:
        return [description[0] for description in cursor.description], rows
    return rows


def _model(raw_query: str, *, measures=(), has_complex_sql=False, amount_name="amount"):
    country = _dim("country_name", source_column_id=label_id("c-cname"))
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas(amount_name, source_column_id=label_id("c-amount"))
    dims = [country, region]
    all_measures = [amount, *measures]
    bq = _bound(
        # The relation consumer now trusts resolved field identities rather
        # than rediscovering referenced names from the full deployed shape.
        measures=all_measures, dimensions=dims, grain=[], raw_query=raw_query,
        from_tables=["test_model"], has_passthrough_expressions=True,
    )
    bq.logical_query.has_complex_sql = has_complex_sql
    db = _join_db(dimensions=dims, measures=all_measures)
    _attach_deployed_shape(bq, db)
    return bq, db


def _golden_model_slug(bq) -> str:
    return bq.model.slug


async def _bind_model_query(raw_query, *, matching_names=False, persona=None,
                            hidden_join_key=False, calculation=None,
                            with_years=False, calculation_table_ids=None, unjoined_alias=None,
                            measure_format=None, default_agg="sum", source_schema=None):
    from src.api.governed_query import _prepare_governed_stages
    from src.parsing.sql_parser import parse_sql_to_ir

    fixture, graph = _model("", amount_name="amount" if matching_names else "net_amount")
    fixture.model.project_id = label_id("project")
    graph.measures[0].format = measure_format
    graph.measures[0].default_agg = default_agg
    graph.dimensions = [
        _dim("country_id" if matching_names else "sort_key", source_column_id=label_id("c-fkey")),
        _dim("bucket", user_defined_attribute_id=label_id("u-bucket")),
    ]
    if hidden_join_key:
        graph.dimensions.append(
            _dim("hidden_join_key", source_column_id=label_id("c-cname"))
        )
    if calculation:
        name, expression = calculation
        dimension = _dim(name)
        dimension.calc_expression = expression
        dimension.calc_expression_tables = (
            [str(label_id(table_id)) for table_id in calculation_table_ids]
            if calculation_table_ids is not None else [str(label_id("t-dim"))]
        )
        graph.dimensions.append(dimension)
    if with_years:
        graph.columns.extend(
            _col(label_id(f"c-{table_id}-year"), label_id(table_id), "year", data_type="integer")
            for table_id in ("t-fact", "t-dim")
        )
    if unjoined_alias:
        graph.tables.append(_tbl(label_id("t-unjoined"), "demo.other_country", unjoined_alias, "dimension"))
    graph.udas = [_uda(
        label_id("u-bucket"), "bucket", label_id("t-fact"),
        "CASE WHEN country_id <= 2 THEN 'A' ELSE 'B' END", output_data_type="varchar",
    )]
    graph.joins[0].join_type = "left"
    graph.joins[0].cardinality = "many_to_one"
    graph.joins[0].population_participation = "preserve_base_rows"
    if source_schema:
        for table in graph.tables:
            table.physical_name = source_schema + "." + table.physical_name.split(".")[-1]
    _attach_deployed_shape(fixture, graph)
    if hidden_join_key:
        fixture.deployed_shape.hidden_column_ids = {label_id("c-cname")}
        fixture.deployed_shape.columns_by_id[str(label_id("c-cname"))]["hidden_reason"] = "join"
    fixture.deployed_shape.semantic_programs = []
    fixture.deployed_shape.fact_groups = []
    db = _PersonaGraphDB(
        tables=graph.tables, columns=graph.columns, dimensions=graph.dimensions,
        measures=graph.measures, joins=graph.joins, udas=graph.udas,
    )
    query = parse_sql_to_ir(raw_query, MODEL_ID)
    with patch("src.semantic.binder._load_model", AsyncMock(return_value=fixture.model)), patch(
        "src.semantic.binder.resolve_deployed_shape", AsyncMock(return_value=fixture.deployed_shape),
    ):
        prepared = await _prepare_governed_stages(
            query, db, model_id=MODEL_ID, principal=None, persona=persona,
        )
    return prepared.bound, db


@pytest.mark.asyncio
@pytest.mark.parametrize("matching_names", [False, True])
async def test_top_level_model_star_uses_bound_aliases_and_uda_values(matching_names):
    key = "country_id" if matching_names else "sort_key"
    amount = "amount" if matching_names else "net_amount"
    bound, db = await _bind_model_query(
        f"SELECT * FROM golden WHERE {key} >= 2 ORDER BY {key}, {amount}",
        matching_names=matching_names,
    )
    assert not bound.has_passthrough_expressions
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    columns, rows = _run(sql, include_columns=True)
    assert columns == [key, "bucket", amount]
    assert rows == [(2, "A", 7.0), (3, "B", 1.0), (3, "B", 2.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("inner,outer,expected_value", [
    ("net_amount", None, 10.0),
    ("net_amount", "q.ratio AS result, q.net_amount", 10.0),
    ("SUM(net_amount)", "q.ratio AS result, q.net_amount", 25.0),
    ("net_amount", "*", 10.0),
    ("SUM(net_amount)", "q.*", 25.0),
])
async def test_governed_measure_format_survives_row_projection_and_aliases(
    inner, outer, expected_value,
):
    from src.api.query_contracts import ExecuteResponse
    from src.semantic.output_measures import bound_output_measures, measures_for_result

    statement = f"SELECT {inner} AS ratio, 0.25 AS net_amount FROM golden"
    if outer:
        statement = f"SELECT {outer} FROM ({statement}) q"
        if outer.endswith("*"):
            statement += " WHERE q.ratio >= 0"
    bound, db = await _bind_model_query(statement, measure_format="percent_2dp")
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    columns, rows = _run(sql, include_columns=True)
    label = "result" if outer and " AS result" in outer else "ratio"
    assert columns == [label, "net_amount"]
    assert rows[0] == (expected_value, 0.25)
    response = ExecuteResponse(
        rows=[dict(zip(columns, row)) for row in rows], columns=columns,
        output_measures=measures_for_result(bound_output_measures(bound), columns),
        route_type="source", aggregate_id=None, execution_ms=0, bytes_processed=0,
        rows_returned=len(rows),
    )
    assert response.model_dump(mode="json")["output_measures"] == {
        label: {"measure_id": str(db.measures[0].id), "measure_name": "net_amount",
                "format": "percent_2dp"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("outer", ["{}", "SELECT q.* FROM ({}) q WHERE q.whole > 0"])
async def test_measure_beside_window_calculations_keeps_its_format(outer):
    from src.semantic.output_measures import bound_output_measures, measures_for_result

    bound, db = await _bind_model_query(outer.format(
        "SELECT sort_key, SUM(net_amount) AS revenue, COUNT(net_amount) AS lines, "
        "SUM(net_amount) * 100.0 / NULLIF(SUM(SUM(net_amount)) OVER (), 0) AS share, "
        "SUM(SUM(net_amount)) OVER () AS whole FROM golden GROUP BY sort_key"
    ), measure_format="percent_2dp")
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    columns, rows = _run(sql, include_columns=True)
    assert columns == ["sort_key", "revenue", "lines", "share", "whole"]
    assert sorted(row[1] for row in rows) == [3.0, 7.0, 15.0]
    outputs = measures_for_result(bound_output_measures(bound), columns)
    # A count of the measure is not in the measure's unit; the share and the
    # total of all groups are calculations.
    assert {label: (measure.measure_id, measure.format) for label, measure in outputs.items()} == {
        "revenue": (str(db.measures[0].id), "percent_2dp"),
        "lines": (str(db.measures[0].id), None),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("expression,default_agg,fmt,value,display", [
    ("VAR_POP(net_amount)", "sum", "percent_2dp", "0.01", "0.01"),
    ("VAR_SAMP(net_amount)", "sum", "percent_2dp", "0.01", "0.01"),
    ("VARIANCE(net_amount)", "sum", "percent_2dp", "0.01", "0.01"),
    ("AVG(net_amount)", "sum", "percent_2dp", "0.01", "1.00%"),
    ("STDDEV_SAMP(net_amount)", "sum", "percent_2dp", "0.01", "1.00%"),
    ("PERCENTILE_CONT(0.42) WITHIN GROUP (ORDER BY net_amount)", "sum", "percent_2dp", "0.01", "1.00%"),
    ("COUNT(net_amount)", "count", "integer", "1234", "1,234"),
    ("COUNT(DISTINCT net_amount)", "count", "integer", "1234", "1,234"),
    ("AVG(net_amount)", "count", "integer", "0.875", "0.875"),
    ("PERCENTILE_CONT(0.42) WITHIN GROUP (ORDER BY net_amount)", "count", "integer", "0.875", "0.875"),
    ("COUNT(net_amount)", "avg", "percent_2dp", "1234", "1234"),
])
async def test_bound_aggregate_displays_the_returned_value_in_its_own_unit(
    expression, default_agg, fmt, value, display,
):
    from decimal import Decimal

    from shared.semantic.kpi_formatter import format_measure_value
    from src.semantic.output_measures import bound_output_measures

    bound, db = await _bind_model_query(
        f"SELECT {expression} AS result FROM golden",
        measure_format=fmt, default_agg=default_agg,
    )
    measure = bound_output_measures(bound)["result"]
    assert measure.measure_id == str(db.measures[0].id)
    assert format_measure_value(Decimal(value), measure.format) == display


@pytest.mark.asyncio
@pytest.mark.parametrize("statement,label,expected_row,display", [
    ("SELECT net_amount AS value FROM golden", "value", (0.875,), "0.875"),
    ("SELECT * FROM golden", "net_amount", (1, "A", 0.875), "0.875"),
    ("SELECT q.value FROM (SELECT net_amount AS value FROM golden) q",
     "value", (0.875,), "0.875"),
    ("SELECT sort_key, net_amount AS value FROM golden GROUP BY sort_key",
     "value", (1, 1234), "1,234"),
    ("SELECT COUNT(net_amount) AS value FROM golden", "value", (1234,), "1,234"),
])
async def test_count_default_formats_counts_and_preserves_raw_detail(
    statement, label, expected_row, display,
):
    from shared.semantic.kpi_formatter import format_measure_value
    from src.semantic.output_measures import bound_output_measures, measures_for_result

    bound, db = await _bind_model_query(statement, measure_format="integer", default_agg="count")
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    columns, rows = _run(sql, include_columns=True, fact_rows=[(1, 0.875, "r1")] * 1234)
    assert rows[0] == expected_row
    outputs = measures_for_result(bound_output_measures(bound), columns)
    measure = outputs[label]
    assert measure.measure_id == str(db.measures[0].id)
    assert format_measure_value(rows[0][columns.index(label)], measure.format) == display


_FACT_KEYS_ROWS = [(1.0, 1), (2.0, 1), (5.0, 1), (7.0, 1), (10.0, 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("statement,columns,rows", [
    ("SELECT AVG(net_amount) AS result FROM golden", ["result"], [(5.0,)]),
    ("SELECT MIN(net_amount) AS lo, MAX(net_amount) AS hi FROM golden", ["lo", "hi"], [(1.0, 10.0)]),
    ("SELECT ROUND(AVG(net_amount), 1) AS result FROM golden", ["result"], [(5.0,)]),
    ("SELECT SUM(net_amount) / COUNT(net_amount) AS result FROM golden", ["result"], [(5.0,)]),
    ("SELECT sort_key, MAX(net_amount) AS m FROM golden GROUP BY sort_key ORDER BY sort_key",
     ["sort_key", "m"], [(1, 10.0), (2, 7.0), (3, 2.0)]),
    # A grouped raw value is projected once beside a statistic of itself.
    ("SELECT net_amount AS value, COUNT(net_amount) AS records FROM golden "
     "GROUP BY net_amount ORDER BY net_amount", ["value", "records"], _FACT_KEYS_ROWS),
    ("SELECT net_amount AS v, net_amount AS w, COUNT(net_amount) AS c FROM golden "
     "GROUP BY net_amount ORDER BY net_amount",
     ["v", "w", "c"], [(value, value, count) for value, count in _FACT_KEYS_ROWS]),
    # Outside its own grouping key a bare measure keeps its default aggregation.
    ("SELECT sort_key, net_amount AS v, COUNT(net_amount) AS c FROM golden "
     "GROUP BY sort_key ORDER BY sort_key", ["sort_key", "v", "c"], [(1, 15.0, 2), (2, 7.0, 1), (3, 3.0, 2)]),
    # A renamed dimension supports the requested statistic.
    ("SELECT MIN(sort_key) AS result FROM golden", ["result"], [(1,)]),
    ("SELECT AVG(sort_key) AS result FROM golden", ["result"], [(2.0,)]),
    ("SELECT COUNT(sort_key) AS result FROM golden", ["result"], [(5,)]),
    ("SELECT COUNT(DISTINCT sort_key) AS result FROM golden", ["result"], [(3,)]),
    ("SELECT MIN(sort_key) AS lo, MAX(sort_key) AS hi FROM golden", ["lo", "hi"], [(1, 3)]),
    # Each statistic is kept when the dimension's spellings differ in case.
    ("SELECT COUNT(SORT_KEY) AS c, MIN(sort_key) AS m FROM golden", ["c", "m"], [(5, 1)]),
    ("SELECT MIN(sort_key) AS m, COUNT(SORT_KEY) AS c FROM golden", ["m", "c"], [(1, 5)]),
    ("SELECT COUNT(SORT_KEY) AS c, MIN(sort_key) AS m, MAX(sort_key) AS x FROM golden",
     ["c", "m", "x"], [(5, 1, 3)]),
])
async def test_source_projection_renders_each_measure_occurrence_from_its_binding(statement, columns, rows):
    """Covers Bug-16245, Bug-16269 and Bug-17089: requested statistics and labels follow the bound field."""
    bound, db = await _bind_model_query(statement)
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    assert _run(sql, include_columns=True) == (columns, rows), sql


_GROUPED_TOTALS = [(1, 15, 2), (2, 7, 1), (3, 3, 2)]


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("statement,default_agg,columns,rows", [
    # A bare measure outside the grouping key is the measure at its own
    # aggregation even when the requested statistic differs.
    ("SELECT sort_key, net_amount AS v, COUNT(net_amount) AS c FROM golden GROUP BY sort_key ORDER BY sort_key",
     "sum", ["sort_key", "v", "c"], _GROUPED_TOTALS),
    ("SELECT sort_key, net_amount AS v, net_amount AS w, COUNT(net_amount) AS c FROM golden "
     "GROUP BY sort_key ORDER BY sort_key",
     "sum", ["sort_key", "v", "w", "c"], [(key, total, total, count) for key, total, count in _GROUPED_TOTALS]),
    ("SELECT sort_key, net_amount, COUNT(net_amount) AS c FROM golden GROUP BY sort_key ORDER BY sort_key",
     "sum", ["sort_key", "net_amount", "c"], _GROUPED_TOTALS),
    ("SELECT sort_key, net_amount AS v, COUNT(net_amount) AS c FROM golden GROUP BY sort_key ORDER BY sort_key",
     "max", ["sort_key", "v", "c"], [(1, 10, 2), (2, 7, 1), (3, 2, 2)]),
    # A single bare occurrence keeps its own SELECT position and label.
    ("SELECT net_amount AS v, sort_key FROM golden GROUP BY sort_key ORDER BY sort_key",
     "sum", ["v", "sort_key"], [(15, 1), (7, 2), (3, 3)]),
    ("SELECT net_amount, sort_key FROM golden GROUP BY sort_key ORDER BY sort_key",
     "sum", ["net_amount", "sort_key"], [(15, 1), (7, 2), (3, 3)]),
    ("SELECT sort_key, net_amount AS v FROM golden GROUP BY sort_key ORDER BY sort_key",
     "sum", ["sort_key", "v"], [(1, 15), (2, 7), (3, 3)]),
    ("SELECT net_amount AS v, sort_key, COUNT(*) AS c FROM golden GROUP BY sort_key ORDER BY sort_key",
     "sum", ["v", "sort_key", "c"], [(15, 1, 2), (7, 2, 1), (3, 3, 2)]),
    ("SELECT net_amount AS v, sort_key FROM golden GROUP BY sort_key ORDER BY sort_key",
     "max", ["v", "sort_key"], [(10, 1), (7, 2), (2, 3)]),
    # A grouped dimension is projected once beside each statistic of itself.
    ("SELECT sort_key AS k, COUNT(sort_key) AS c FROM golden GROUP BY sort_key ORDER BY sort_key",
     "sum", ["k", "c"], [(1, 2), (2, 1), (3, 2)]),
    ("SELECT sort_key AS k, MIN(sort_key) AS m FROM golden GROUP BY sort_key ORDER BY sort_key",
     "sum", ["k", "m"], [(1, 1), (2, 2), (3, 3)]),
    ("SELECT sort_key AS k, COUNT(DISTINCT sort_key) AS c FROM golden GROUP BY sort_key ORDER BY sort_key",
     "sum", ["k", "c"], [(1, 1), (2, 1), (3, 1)]),
    ("SELECT COUNT(sort_key) AS c, sort_key AS k FROM golden GROUP BY sort_key ORDER BY sort_key",
     "sum", ["c", "k"], [(2, 1), (1, 2), (2, 3)]),
    # The sort keeps the dimension's own binding on the written-order path too.
    ("SELECT sort_key AS k, COUNT(sort_key) AS c FROM golden GROUP BY sort_key ORDER BY sort_key NULLS FIRST",
     "sum", ["k", "c"], [(1, 2), (2, 1), (3, 2)]),
    ("SELECT sort_key AS k, COUNT(sort_key) AS c, MAX(sort_key) AS m FROM golden "
     "GROUP BY sort_key ORDER BY sort_key",
     "sum", ["k", "c", "m"], [(1, 2, 1), (2, 1, 2), (3, 2, 3)]),
    # A measure in the grouping key is read at row level.
    ("SELECT net_amount AS v, COUNT(net_amount) AS c FROM golden GROUP BY net_amount ORDER BY net_amount",
     "sum", ["v", "c"], _FACT_KEYS_ROWS),
    # The sort reads the grouped raw value, never a statistic of the same measure.
    ("SELECT net_amount AS v, COUNT(net_amount) AS c FROM golden "
     "GROUP BY net_amount ORDER BY net_amount DESC NULLS LAST",
     "sum", ["v", "c"], list(reversed(_FACT_KEYS_ROWS))),
])
async def test_grouped_bare_measure_spellings_execute_on_postgres(statement, default_agg, columns, rows):
    """Bug-17088, Bug-17099, Bug-17100, Bug-17144, Bug-17713 and Bug-17744.

    Each grouped occurrence keeps its bound role, aggregation, position and sort.
    """
    import asyncpg
    from sqlalchemy.engine import make_url
    from shared.tests.real_pg import require_real_pg_urls

    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(make_url(url).set(drivername="postgresql").render_as_string(hide_password=False))
    try:
        await conn.execute("CREATE TEMP TABLE sales(country_id integer, amount numeric, region text)")
        await conn.execute("CREATE TEMP TABLE country(id integer, country_name text)")
        await conn.executemany("INSERT INTO sales VALUES ($1, $2, $3)", _FACT)
        await conn.executemany("INSERT INTO country VALUES ($1, $2)", _COUNTRY)
        bound, db = await _bind_model_query(statement, default_agg=default_agg, source_schema="pg_temp")
        sql = await rewrite_for_source(bound, db, target_dialect="postgres")
        prepared = await conn.prepare(sql)
        assert [attribute.name for attribute in prepared.get_attributes()] == columns, sql
        assert [tuple(row) for row in await prepared.fetch()] == rows, sql
    finally:
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("owner,years", [("d", (1, 2, 3)), ("f", (2, 1, 0))])
@pytest.mark.parametrize("statement,expected", [
    ("SELECT sort_key, reporting_year, net_amount FROM golden ORDER BY sort_key, net_amount",
     lambda year: [(1, year[1], 5.0), (1, year[1], 10.0), (2, year[2], 7.0), (3, year[3], 1.0), (3, year[3], 2.0)]),
    ("SELECT reporting_year, SUM(net_amount) AS total FROM golden GROUP BY reporting_year ORDER BY reporting_year",
     lambda year: sorted([(year[1], 15.0), (year[2], 7.0), (year[3], 3.0)])),
    ("SELECT net_amount FROM golden WHERE reporting_year = 2025 ORDER BY net_amount",
     lambda year: [(amount,) for key, amount in sorted((k, a) for k, a, _ in _FACT) if year[key] == 2025]),
    ("SELECT reporting_year + 1 AS next_year FROM golden ORDER BY 1",
     lambda year: sorted((year[key] + 1,) for key, _, _ in _FACT)),
])
async def test_calculated_dimension_reads_the_table_its_definition_names(owner, years, statement, expected):
    """Covers Bug-15177: a qualified column is read from its own joined table on every clause and route."""
    bound, db = await _bind_model_query(
        statement, calculation=("reporting_year", f"{owner}.year + 2023"), with_years=True,
        calculation_table_ids=("t-fact", "t-dim"),
    )
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    _, rows = _run(sql, include_columns=True, with_years=True)
    assert rows == expected({key: year + 2023 for key, year in zip((1, 2, 3), years)})


@pytest.mark.asyncio
@pytest.mark.parametrize("security_owners", [(), (("country_name", "country"),)])
async def test_top_level_physical_star_keeps_the_physical_projection(security_owners):
    """Internal physical fallback stays physical; it grants no user FROM access."""
    from src.parsing.sql_parser import parse_sql_to_ir

    bound, db = await _bind_model_query("SELECT * FROM golden")
    bound.logical_query = parse_sql_to_ir(
        "SELECT * FROM demo.sales WHERE country_id >= 2 ORDER BY country_id, amount", MODEL_ID,
    )
    if security_owners:
        # SEM-04: physical fallback cannot prove an unprojected RLS owner.
        with pytest.raises(SemanticBindingError, match=r"RLS SELECT \*"):
            await rewrite_for_source(
                bound, db, target_dialect="postgres", security_column_owners=security_owners,
            )
        return
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    columns, rows = _run(sql, include_columns=True)
    assert columns == ["country_id", "amount", "region", "qty"]
    assert rows == [(2, 7.0, "r2", 1), (3, 1.0, "r3", 1), (3, 2.0, "r3", 1)]


@pytest.mark.asyncio
async def test_top_level_model_star_does_not_admit_a_physical_from_table():
    from src.api.governed_query import GovernedPreparationError

    with pytest.raises(GovernedPreparationError, match="Unknown table.*sales") as refused:
        await _bind_model_query("SELECT * FROM demo.sales")
    assert isinstance(refused.value.cause, SemanticBindingError)


def _star_persona():
    return types.SimpleNamespace(
        id="persona-star", model_id=MODEL_ID, name="Keys and amount",
        included_dimension_ids=[label_id("d-sort_key")], included_measure_ids=[label_id("m-net_amount")],
        included_hierarchy_ids=[], default_filters={str(label_id("d-sort_key")): 3},
        includes_hidden_columns=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("projection", "defaults", "where", "calculation", "expected"), [
    ("*", {"sort_key": 3}, "", None, [(3, 1.0), (3, 2.0)]),
    ("*", {"hidden_join_key": "FR"}, "", None, [(2, 7.0)]),
    ("*", {"bucket": "A"}, "WHERE sort_key = 2 OR sort_key = 3 ", None, [(2, 7.0)]),
    ("*", {"normalized_country": "fr"}, "", ("normalized_country", "LOWER(d.country_name)"), [(2, 7.0)]),
    pytest.param("*", {"reporting_year": "2025"}, "", ("reporting_year", "d.year + 2023"),
                 [(2, 7.0)], id="numeric-calculation"),
    pytest.param("*", {"year_caption": "2025"}, "", ("year_caption", "CAST(d.id + 2023 AS TEXT) || ''"),
                 [(2, 7.0)], id="text-calculation"),
    pytest.param("sort_key, net_amount", {"reporting_year": "2025"}, "",
                 ("reporting_year", "d.year + 2023"), [(2, 7.0)], id="explicit-numeric-calculation"),
    pytest.param("sort_key, net_amount", {"year_caption": "2025"}, "",
                 ("year_caption", "CAST(d.id + 2023 AS TEXT) || ''"), [(2, 7.0)], id="explicit-text-calculation"),
])
async def test_model_query_keeps_persona_projection_and_default_filter(projection, defaults, where, calculation, expected):
    persona = _star_persona()
    persona.default_filters = {str(label_id(f"d-{name}")): value for name, value in defaults.items()}
    with_years = "reporting_year" in defaults
    bound, db = await _bind_model_query(
        f"SELECT {projection} FROM golden {where}ORDER BY sort_key, net_amount", persona=persona,
        hidden_join_key="hidden_join_key" in defaults,
        calculation=calculation,
        with_years=with_years,
    )
    assert bound.persona_narrowed_star == (projection == "*")
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    columns, rows = _run(sql, include_columns=True, with_years=with_years)
    assert columns == ["sort_key", "net_amount"]
    assert rows == expected
    if projection != "*":
        bigquery_sql = await rewrite_for_source(bound, db, target_dialect="bigquery")
        predicate = sqlglot.parse_one(bigquery_sql, read="bigquery").args["where"].this
        assert isinstance(predicate.expression, sqlglot.exp.Literal)
        assert predicate.expression.is_string is (calculation[0] == "year_caption")


@pytest.mark.asyncio
@pytest.mark.parametrize("projection", ["*", "sort_key, net_amount"])
@pytest.mark.parametrize(("expression", "owner_ids", "unjoined_alias"), [
    pytest.param("year + 2023", ("t-fact", "t-dim"), None, id="joined-duplicate-column"),
    pytest.param("year + 2023", (), None, id="legacy-duplicate-column"),
    pytest.param("missing.year + 2023", ("t-fact", "t-dim"), None, id="missing-qualifier"),
    pytest.param("d.year + 2023", ("t-dim",), "D", id="ambiguous-qualifier"),
])
async def test_model_query_refuses_unbound_calculated_default(
    projection, expression, owner_ids, unjoined_alias,
):
    persona = _star_persona()
    persona.default_filters = {str(label_id("d-reporting_year")): "2025"}
    bound, db = await _bind_model_query(
        f"SELECT {projection} FROM golden", persona=persona,
        calculation=("reporting_year", expression), with_years=True,
        calculation_table_ids=owner_ids, unjoined_alias=unjoined_alias,
    )
    with pytest.raises(SemanticBindingError, match=r"calculated dimension expression|reporting_year"):
        await rewrite_for_source(bound, db, target_dialect="postgres")


@pytest.mark.asyncio
@pytest.mark.parametrize("sort_expression", ["LOWER(hidden_join_key)", "hidden_join_key"])
async def test_star_sort_on_curation_hidden_join_key_keeps_page(sort_expression):
    bound, db = await _bind_model_query(
        f"SELECT * FROM golden ORDER BY {sort_expression}, sort_key, "
        "net_amount LIMIT 2 OFFSET 1",
        hidden_join_key=True,
    )
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    columns, rows = _run(sql, include_columns=True)
    assert columns == ["sort_key", "bucket", "net_amount"]
    assert rows == [(1, "A", 5.0), (1, "A", 10.0)]


@pytest.mark.asyncio
async def test_top_level_model_star_refuses_persona_excluded_filter():
    from fastapi import HTTPException
    from src.api.governed_query import GovernedPreparationError

    persona = _star_persona()
    persona.default_filters = {str(label_id("d-bucket")): "B"}
    with pytest.raises(GovernedPreparationError) as refused:
        await _bind_model_query(
            "SELECT * FROM golden WHERE bucket = 'A'", persona=persona,
        )
    error = refused.value.cause
    assert isinstance(error, HTTPException)
    assert error.status_code == 403
    assert error.detail["error_code"] == "OBJECT_NOT_AVAILABLE"


@pytest.mark.asyncio
async def test_top_level_model_star_keeps_unprojected_security_owner():
    from shared.security.predicate_compiler import CompiledPredicate
    from src.routing.router import _inject_security_where

    bound, db = await _bind_model_query(
        "SELECT * FROM golden WHERE sort_key >= 2 ORDER BY sort_key, net_amount",
    )
    compiled = CompiledPredicate(
        sql_expression="country_name = 'UK'", active_rule_ids=("rule-1",),
        security_dimension_columns=("country_name",),
        security_column_owners=(("country_name", "country"),),
    )
    sql = await rewrite_for_source(
        bound, db, target_dialect="postgres",
        security_column_owners=compiled.security_column_owners,
    )
    sql = _inject_security_where(sql, compiled)
    columns, rows = _run(sql, include_columns=True)
    assert columns == ["sort_key", "bucket", "net_amount"]
    assert rows == [(3, "B", 1.0), (3, "B", 2.0)]


@pytest.mark.asyncio
async def test_top_level_model_star_refuses_an_unresolvable_security_owner():
    bound, db = await _bind_model_query("SELECT * FROM golden WHERE sort_key >= 2")
    with pytest.raises(SemanticBindingError, match="RLS security owner") as error:
        await rewrite_for_source(
            bound, db, target_dialect="postgres",
            security_column_owners=(("country_name", "private_missing_owner"),),
        )
    assert "private_missing_owner" not in str(error.value)


def _identity_collision_model():
    """A source column shares its spelling with a different model field."""
    fact = _tbl(label_id("t-bank"), "demo.bank_source", "b")
    columns = [
        _col(label_id("c-pay"), label_id("t-bank"), "pay", data_type="numeric"),
        _col(label_id("c-secret-pay"), label_id("t-bank"), "secret_pay", data_type="numeric"),
    ]
    allowed = _dim("public_metric", source_column_id=label_id("c-pay"))
    allowed.physical_column = "pay"
    excluded = _dim("pay", source_column_id=label_id("c-secret-pay"))
    excluded.physical_column = "secret_pay"
    db = FakeDB(tables=[fact], columns=columns, dimensions=[allowed, excluded])
    model = types.SimpleNamespace(
        id=MODEL_ID, slug="bank", display_name="payments",
        deployed_version_id="v1", status="active", aggregations_enabled=True,
    )
    from conftest import deployed_shape_from_rows

    shape = deployed_shape_from_rows(
        tables=db.tables, columns=db.columns, joins=[], udas=[],
        measures=[], dimensions=db.dimensions,
    )
    shape.semantic_programs = []
    shape.fact_groups = []
    return model, shape, db, allowed


class _PersonaGraphDB(FakeDB):
    async def execute(self, stmt):
        try:
            return await super().execute(stmt)
        except AssertionError:
            pass

        class _EmptyResult:
            def all(self):
                return []

            def scalars(self):
                from result_fakes import ScalarResult
                return ScalarResult([])

        return _EmptyResult()


def _run_identity_sql(sql: str):
    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH DATABASE ':memory:' AS demo")
    conn.execute('CREATE TABLE demo.bank_source ("pay" NUMERIC, "secret_pay" NUMERIC)')
    conn.execute("INSERT INTO demo.bank_source VALUES (10, 999)")
    return conn.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0]).fetchall()


async def _bind_identity_query(sql: str, *, input_dialect: str = "postgres"):
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model

    model, shape, db, _allowed = _identity_collision_model()
    db = _PersonaGraphDB(
        tables=db.tables, columns=db.columns, dimensions=db.dimensions,
        measures=[], joins=[], udas=[],
    )
    query = parse_sql_to_ir(sql, MODEL_ID, input_dialect=input_dialect)
    with patch(
        "src.semantic.binder._load_model", new=AsyncMock(return_value=model),
    ), patch(
        "src.semantic.binder.resolve_deployed_shape",
        new=AsyncMock(return_value=shape),
    ):
        bound = await bind_query_to_model(query, db)
    return bound, db


@pytest.mark.asyncio
@pytest.mark.parametrize("statement", [
    "SELECT COALESCE(pay, 0) AS x FROM bank",
    "SELECT completed.*, SQRT(completed.x) AS root FROM (SELECT SUM(pay) AS x FROM bank) AS completed",
    "SELECT completed.*, SQRT(completed.x) AS root FROM (SELECT SUM(pay) AS x FROM public.bi_bank) AS completed",
])
async def test_passthrough_binds_the_published_persona_field(statement):
    """Round-3 review GW3-01 / Bug-10752: preserve the bound field identity.

    The persona exposes public_metric. The other field is excluded even
    though its name matches the source column that public_metric reads.
    """
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.security.persona_gate import bind_query_with_persona_surface

    model, shape, db, allowed = _identity_collision_model()
    db = _PersonaGraphDB(
        tables=db.tables, columns=db.columns, dimensions=db.dimensions,
        measures=[], joins=[], udas=[],
    )
    physical = parse_sql_to_ir(statement, MODEL_ID)
    published = parse_sql_to_ir(statement.replace("pay", "public_metric"), MODEL_ID)
    physical.relation_aliases = published.relation_aliases = {"bi_bank": str(model.id)}
    persona = types.SimpleNamespace(
        id="persona-public-metric", model_id=MODEL_ID,
        included_dimension_ids=[allowed.id], included_measure_ids=[],
        included_hierarchy_ids=[], default_filters={}, name="Public metric",
    )

    with patch(
        "src.semantic.binder._load_model", new=AsyncMock(return_value=model),
    ), patch(
        "src.semantic.binder.resolve_deployed_shape",
        new=AsyncMock(return_value=shape),
    ):
        with pytest.raises(SemanticBindingError, match="Use the published field name 'public_metric'"):
            await bind_query_with_persona_surface(physical, db, persona=persona)
        bound = await bind_query_with_persona_surface(published, db, persona=persona)

    assert [dimension.id for dimension in bound.resolved_dimensions] == [allowed.id]
    raw_tree = sqlglot.parse_one(bound.logical_query.raw_query, read="postgres")
    _names, bound_dims, bound_measures = referenced_model_fields(
        raw_tree, shape, bound, preserve_reference_names=True,
    )
    assert [dimension.id for dimension in bound_dims] == [allowed.id]
    assert bound_measures == []
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    # Different source values make re-binding to the excluded semantic field
    # observable: the old model-relation consumer returned 999 here.
    expected = [(10, 10 ** 0.5)] if "completed" in statement else [(10,)]
    assert _run_identity_sql(sql) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["case", "derived-and-cte", "output-alias", "qualified-order", "order-expression", "group-output-alias"])
async def test_bug10536_mixed_case_bound_output_executes_on_postgres(shape):
    """Postgres folds bare names; only reads of the bound model are quoted."""
    import uuid
    from decimal import Decimal
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from shared.tests.real_pg import require_real_pg_urls

    (url,) = require_real_pg_urls("TESSALLITE_ROUND_TRIP_TEST_DB_URL")
    schema = "g11_case_" + uuid.uuid4().hex
    case = "CASE WHEN m.RegionLevel = 'UK' THEN 'yes' ELSE 'no' END"
    if shape == "derived-and-cte":
        raw = (
            "WITH local_input AS (SELECT 7 AS RegionLevel) "
            "SELECT bucket, SUM(total), MAX(local_value) FROM ("
            f"SELECT {case} AS bucket, m.amount AS total, local_input.RegionLevel AS local_value "
            "FROM test_model AS m CROSS JOIN local_input) AS d "
            "GROUP BY bucket ORDER BY bucket"
        )
        expected = [("no", Decimal(7), 7), ("yes", Decimal(18), 7)]
    elif shape == "group-output-alias":
        raw = (
            'SELECT CASE WHEN m."RegionLevel" IN (\'UK\', \'FR\') THEN \'Europe\' ELSE \'Other\' END AS regionlevel, '
            'SUM(m.amount) FROM test_model AS m GROUP BY regionlevel ORDER BY regionlevel'
        )
        expected = [("Europe", Decimal(25))]
    elif shape in {"output-alias", "qualified-order", "order-expression"}:
        order = {
            "output-alias": "RegionLevel",
            "qualified-order": 'm."RegionLevel"',
            "order-expression": '"RegionLevel" || \'\'',
        }[shape]
        raw = ('SELECT CASE WHEN m."RegionLevel" = \'UK\' THEN 0 ELSE 1 END AS regionlevel, '
               f'SUM(m.amount) FROM test_model AS m GROUP BY m."RegionLevel" ORDER BY {order}')
        expected = [(0, Decimal(18)), (1, Decimal(7))]
        if shape != "output-alias":
            expected.reverse()
    else:
        raw = (f"SELECT {case} AS bucket, SUM(m.amount) FROM test_model AS m "
               f"GROUP BY {case} ORDER BY bucket")
        expected = [("no", Decimal(7)), ("yes", Decimal(18))]
    bound, db = _model(raw, has_complex_sql=shape == "derived-and-cte")
    bound.model.slug = "test_model"
    bound.resolved_dimensions[0].name = "RegionLevel"
    bound.resolved_dimensions_by_name = {d.name: d for d in bound.resolved_dimensions}
    for table in db.tables:
        table.physical_name = schema + "." + table.physical_name.split(".")[-1]
    _attach_deployed_shape(bound, db)
    engine = create_async_engine(url)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.execute(text(f'CREATE TABLE "{schema}".sales (country_id integer, amount numeric, region text)'))
            await connection.execute(text(f'CREATE TABLE "{schema}".country (id integer, country_name text)'))
            for country_id, amount, region in _FACT:
                await connection.execute(text(f'INSERT INTO "{schema}".sales VALUES (:id, :amount, :region)'),
                                         {"id": country_id, "amount": amount, "region": region})
            for country_id, country_name in _COUNTRY:
                await connection.execute(text(f'INSERT INTO "{schema}".country VALUES (:id, :name)'),
                                         {"id": country_id, "name": country_name})
            sql = await rewrite_for_source(bound, db, target_dialect="postgres")
            assert [tuple(row) for row in (await connection.execute(text(sql))).all()] == expected
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


def _relation_alias_query(shape):
    if shape == "correlated":
        return ('SELECT "A".country_name FROM golden AS "A" WHERE EXISTS ('
                'SELECT 1 FROM golden AS "a" WHERE "A".amount < "a".amount) ORDER BY 1')
    if shape == "unquoted":
        return ('SELECT a.country_name, b.amount FROM golden AS A '
                'JOIN golden AS B ON a.amount < b.amount ORDER BY 1, 2')
    return ('SELECT "A".country_name, "a".amount FROM golden AS "A" '
            'JOIN golden AS "a" ON "A".amount < "a".amount ORDER BY 1, 2')


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["quoted", "correlated", "unquoted"])
async def test_model_relation_preserves_quoted_alias_source_identity(shape):
    bound, db = _model(_relation_alias_query(shape), has_complex_sql=True)
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    tree = sqlglot.parse_one(sql, read="postgres")
    predicate = tree.find(sqlglot.exp.LT)
    # This checks relation identities, not rendered SQL spelling.
    left = tree.args["from_"].this.alias
    right = (tree.find(sqlglot.exp.Exists).this.args["from_"].this.alias
             if shape == "correlated" else tree.args["joins"][0].this.alias)
    expected = (left, right)
    assert (predicate.this.table, predicate.expression.table) == expected
    assert tree.expressions[0].table == expected[0]


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("shape", ["quoted", "correlated", "unquoted"])
async def test_model_relation_quoted_alias_results_match_postgres(shape):
    import asyncpg
    from shared.tests.real_pg import require_real_pg_urls

    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    from sqlalchemy.engine import make_url

    conn = await asyncpg.connect(make_url(url).set(drivername="postgresql").render_as_string(hide_password=False))
    try:
        await conn.execute('CREATE TEMP TABLE sales(country_id integer, amount numeric, region text)')
        await conn.execute('CREATE TEMP TABLE country(id integer, country_name text)')
        await conn.executemany('INSERT INTO sales VALUES ($1, $2, $3)', _FACT)
        await conn.executemany('INSERT INTO country VALUES ($1, $2)', _COUNTRY)
        await conn.execute('CREATE TEMP VIEW golden AS SELECT c.country_name, s.region, s.amount '
                           'FROM sales s LEFT JOIN country c ON c.id = s.country_id')
        raw = _relation_alias_query(shape)
        bound, db = _model(raw, has_complex_sql=True)
        for table in db.tables:
            table.physical_name = 'pg_temp.' + table.physical_name.split('.')[-1]
        _attach_deployed_shape(bound, db)
        expected = [tuple(row) for row in await conn.fetch(raw)]
        assert expected  # Each witness must distinguish the wrong self-comparison.
        sql = await rewrite_for_source(bound, db, target_dialect="postgres")
        assert [tuple(row) for row in await conn.fetch(sql)] == expected
    finally:
        await conn.close()


@pytest.mark.integration
@pytest.mark.parametrize(("projection", "alias_list", "columns", "aggregate", "unnamed"), [
    ("q.*", '"Member", RENAMED_TOTAL', ["Member", "renamed_total"], True, False),
    ("*", '"Member"', ["Member", "total"], True, False),
    ("q.*", '"Member", "Member"', ["Member", "Member"], True, False),
    ('q."Member"', '"Member", total', ["Member"], True, False),
    ("q.*", '"Member", renamed_total', ["Member", "renamed_total"], False, False),
    ("*", '"Member", renamed_total', ["Member", "renamed_total", "?column?"], False, True),
], ids=[
    "qualified-star", "partial-list", "duplicate-label", "qualified-column",
    "detail-star", "unnamed-sibling",
])
async def test_derived_column_aliases_preserve_governed_metadata(
    projection, alias_list, columns, aggregate, unnamed,
):
    import asyncpg
    from sqlalchemy.engine import make_url
    from shared.tests.real_pg import require_real_pg_urls
    from src.api.routes import _execute_dimension_types
    from src.semantic.output_measures import bound_output_measures, measures_for_result

    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(make_url(url).set(drivername="postgresql").render_as_string(hide_password=False))
    try:
        await conn.execute("CREATE TEMP TABLE sales(country_id integer, amount numeric, region text)")
        await conn.executemany("INSERT INTO sales VALUES ($1, $2, $3)", _FACT)
        inner = ("SELECT sort_key, SUM(net_amount) AS total FROM golden GROUP BY sort_key"
                 if aggregate else "SELECT sort_key, net_amount AS total FROM golden")
        if unnamed:
            inner = "SELECT sort_key, net_amount AS total, net_amount + 1 FROM golden"
        statement = f"SELECT {projection} FROM ({inner}) q({alias_list})"
        bound, db = await _bind_model_query(statement, measure_format="percent_2dp", source_schema="pg_temp")
        sql = await rewrite_for_source(bound, db, target_dialect="postgres")
        prepared = await conn.prepare(sql)
        returned_columns = [attribute.name for attribute in prepared.get_attributes()]
        assert returned_columns == columns
        expected_rows = ([(1, 15), (2, 7), (3, 3)] if aggregate
                         else [(key, amount) for key, amount, _ in _FACT])
        if len(columns) == 1:
            expected_rows = [(key,) for key, _ in expected_rows]
        if unnamed:
            expected_rows = [(key, amount, amount + 1) for key, amount in expected_rows]
        assert sorted(tuple(row) for row in await prepared.fetch()) == sorted(expected_rows)
        outputs = measures_for_result(bound_output_measures(bound), returned_columns)
        if len(set(columns)) != len(columns):
            assert not outputs
            assert await _execute_dimension_types(bound, returned_columns, db) == {}
            return
        if len(columns) > 1:
            assert outputs is not None and set(outputs) == {columns[1]}
            assert outputs[columns[1]].measure_id == str(db.measures[0].id)
            assert outputs[columns[1]].format == "percent_2dp"
        else:
            assert outputs == {}
        assert await _execute_dimension_types(bound, returned_columns, db) == {"Member": "integer"}
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_model_relation_group_by_output_alias_preserves_postgres_resolution():
    """Unquoted GROUP BY regionlevel with SELECT ... AS regionlevel over a
    mixed-case joined dimension RegionLevel must resolve to the output alias
    (combining UK and US into 'U'), while an exact-case input column match
    still resolves to the input column."""
    from sqlglot import exp
    from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

    def _exec_with_pg_case_rules(conn: sqlite3.Connection, pg_sql: str):
        tree = normalize_identifiers(sqlglot.parse_one(pg_sql, read="postgres"), dialect="postgres")
        for ident in tree.find_all(exp.Identifier):
            if ident.name != ident.name.lower():
                ident.set("this", f"__pg_cs_{ident.name}")
        return conn.execute(tree.sql(dialect="sqlite")).fetchall()

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute(
            'CREATE TABLE demo.sales ("country_id" INTEGER, "amount" REAL, "region" TEXT, "qty" INTEGER)'
        )
        conn.execute('CREATE TABLE demo.country ("id" INTEGER, "country_name" TEXT, "fiscal_period" TEXT)')
        conn.executemany("INSERT INTO demo.sales VALUES (?, ?, ?, 1)", _FACT)
        # Country 1 is 'UK' (15.0), Country 2 is 'FR' (7.0), Country 3 is 'US' (3.0).
        conn.executemany(
            "INSERT INTO demo.country VALUES (?, ?, 'P1')",
            [(1, "UK"), (2, "FR"), (3, "US")],
        )

        raw_alias = (
            'SELECT SUBSTR(m."RegionLevel", 1, 1) AS regionlevel, SUM(m.amount) '
            'FROM test_model AS m GROUP BY regionlevel ORDER BY regionlevel'
        )
        bound, db = _model(raw_alias, has_complex_sql=True)
        bound.model.slug = "test_model"
        bound.resolved_dimensions[0].name = "RegionLevel"
        bound.resolved_dimensions_by_name = {d.name: d for d in bound.resolved_dimensions}
        _attach_deployed_shape(bound, db)
        sql = await rewrite_for_source(bound, db, target_dialect="postgres")
        assert _exec_with_pg_case_rules(conn, sql) == [("F", 7.0), ("U", 18.0)]

        # When the GROUP BY name case-sensitively matches the published input column
        # ("RegionLevel" quoted), PostgreSQL groups by the input column.
        raw_input = (
            'SELECT SUBSTR(m."RegionLevel", 1, 1) AS regionlevel, SUM(m.amount) '
            'FROM test_model AS m GROUP BY "RegionLevel" ORDER BY "RegionLevel"'
        )
        bound_in, db_in = _model(raw_input, has_complex_sql=True)
        bound_in.model.slug = "test_model"
        bound_in.resolved_dimensions[0].name = "RegionLevel"
        bound_in.resolved_dimensions_by_name = {d.name: d for d in bound_in.resolved_dimensions}
        _attach_deployed_shape(bound_in, db_in)
        sql_in = await rewrite_for_source(bound_in, db_in, target_dialect="postgres")
        assert _exec_with_pg_case_rules(conn, sql_in) == [("F", 7.0), ("U", 15.0), ("U", 3.0)]
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_unrestricted_passthrough_keeps_canonical_semantic_name_precedence():
    """An exact semantic name still wins over another field's physical alias."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model

    model, shape, db, _allowed = _identity_collision_model()
    db = _PersonaGraphDB(
        tables=db.tables, columns=db.columns, dimensions=db.dimensions,
        measures=[], joins=[], udas=[],
    )
    query = parse_sql_to_ir(
        "SELECT COALESCE(pay, 0) AS x FROM bank", MODEL_ID,
    )
    with patch(
        "src.semantic.binder._load_model", new=AsyncMock(return_value=model),
    ), patch(
        "src.semantic.binder.resolve_deployed_shape",
        new=AsyncMock(return_value=shape),
    ):
        bound = await bind_query_to_model(query, db)

    assert [dimension.id for dimension in bound.resolved_dimensions] == [label_id("d-pay")]
    assert bound.resolved_dimensions[0].source_column_id == label_id("c-secret-pay")
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    assert _run_identity_sql(sql) == [(999,)]


@pytest.mark.asyncio
async def test_passthrough_rewrite_refuses_an_unsubstituted_model_display_name():
    """Round-3 review GW3-02 / Bug-10753: do not execute a display name as a table."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model

    model, shape, db, _allowed = _identity_collision_model()
    db = _PersonaGraphDB(
        tables=db.tables, columns=db.columns, dimensions=db.dimensions,
        measures=[], joins=[], udas=[],
    )
    query = parse_sql_to_ir(
        "SELECT COALESCE(pay, 0) AS x FROM payments", MODEL_ID,
    )
    with patch(
        "src.semantic.binder._load_model", new=AsyncMock(return_value=model),
    ), patch(
        "src.semantic.binder.resolve_deployed_shape",
        new=AsyncMock(return_value=shape),
    ):
        bound = await bind_query_to_model(query, db)

    assert bound.model.slug == "bank"
    with pytest.raises(SemanticBindingError, match="model|table|substitut"):
        await rewrite_for_source(bound, db, target_dialect="postgres")


@pytest.mark.asyncio
async def test_passthrough_rewrite_refuses_display_join_alongside_model_slug():
    """GW3-02 / Bug-10753: a slug table does not excuse an unhandled display table."""
    bound, db = await _bind_identity_query(
        "SELECT 1 AS x FROM bank a JOIN payments b ON 1 = 1",
    )

    with pytest.raises(SemanticBindingError, match="display name|model slug"):
        await rewrite_for_source(bound, db, target_dialect="postgres")


@pytest.mark.asyncio
async def test_passthrough_rewrite_refuses_display_name_in_foreign_input_dialect():
    """GW3-02 / Bug-10753: dialect fallback must not run an unbound display table."""
    bound, db = await _bind_identity_query(
        "SELECT COALESCE(pay, 0) AS x FROM `payments`", input_dialect="bigquery",
    )

    assert bound.has_passthrough_expressions
    with pytest.raises(SemanticBindingError, match="display name|model slug"):
        await rewrite_for_source(bound, db, target_dialect="postgres")


@pytest.mark.asyncio
async def test_passthrough_rewrite_keeps_cte_named_after_model_display_name():
    """The display spelling is a CTE scope here, not a physical source table."""
    bound, db = await _bind_identity_query(
        "WITH payments AS (SELECT public_metric FROM bank) "
        "SELECT public_metric FROM payments",
    )

    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    assert _run_identity_sql(sql) == [(10,)]


@pytest.mark.asyncio
async def test_narrowed_passthrough_without_bound_fields_fails_closed():
    """A narrowed surface with missing field identities cannot use the full shape."""
    bq, db = _model(
        "SELECT COALESCE(country_name, '') AS x FROM golden",
        has_complex_sql=True,
    )
    bq.logical_query.from_tables = ["golden"]
    bq.persona_narrowed_star = True
    bq.resolved_dimensions = []
    bq.resolved_dimensions_by_name = {}
    bq.resolved_measures = []

    with pytest.raises(SemanticBindingError, match="bound identities"):
        await rewrite_for_source(bq, db, target_dialect="postgres")


@pytest.mark.asyncio
async def test_complex_passthrough_retains_the_unrestricted_bound_measure_identity():
    """Round-3 review GW3-01 / Bug-10752: complex SQL keeps owner-bound measures.

    The binder intentionally clears the per-name resolved-measure list for
    complex SQL, while its containment owner admits the query against the full
    deployed model for an unrestricted caller. Both the fact-group selector
    and source relation must therefore use that same deployed identity.
    """
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model

    template, db = _model("", has_complex_sql=True, amount_name="net_amount")
    model = template.model
    shape = template.deployed_shape
    shape.semantic_programs = []
    shape.fact_groups = []
    query = parse_sql_to_ir(
        "WITH amount_rows AS (SELECT net_amount FROM golden) "
        "SELECT SUM(net_amount) AS total FROM amount_rows",
        MODEL_ID,
    )

    with patch(
        "src.semantic.binder._load_model", new=AsyncMock(return_value=model),
    ), patch(
        "src.semantic.binder.resolve_deployed_shape",
        new=AsyncMock(return_value=shape),
    ):
        bound = await bind_query_to_model(query, db)

    assert bound.logical_query.has_complex_sql
    assert bound.resolved_measures == []
    _dims, measures = complex_statement_fields(bound)
    assert [measure.id for measure in measures] == [shape.measures[0].id]

    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    assert _run(sql) == [(25.0,)]


@pytest.mark.asyncio
@pytest.mark.parametrize("raw, expected", [
    (
        "SELECT region, CASE WHEN amount > 5 THEN 'big' ELSE 'small' END AS size, "
        "SUM(amount) AS s FROM golden "
        "GROUP BY region, CASE WHEN amount > 5 THEN 'big' ELSE 'small' END",
        [("r1", "big", 10.0), ("r1", "small", 5.0), ("r2", "big", 7.0), ("r3", "small", 3.0)],
    ),
    (
        "SELECT region, amount + 0 AS a, SUM(amount) AS s FROM golden "
        "GROUP BY region, amount + 0",
        [("r1", 5.0, 5.0), ("r1", 10.0, 10.0), ("r2", 7.0, 7.0), ("r3", 1.0, 1.0), ("r3", 2.0, 2.0)],
    ),
])
async def test_measure_used_as_a_plain_column_and_totalled_is_one_identity(raw, expected):
    """Bug-10853: a measure banded in an expression and totalled in the same
    statement is bound once as a column and once as a measure. It is the same
    model object, so the statement is answered."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model

    template, db = _model("")
    shape = template.deployed_shape
    shape.semantic_programs = []
    shape.fact_groups = []
    with patch(
        "src.semantic.binder._load_model", new=AsyncMock(return_value=template.model),
    ), patch(
        "src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape),
    ):
        bound = await bind_query_to_model(parse_sql_to_ir(raw, MODEL_ID), db)
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    assert sorted(_run(sql)) == expected


@pytest.mark.asyncio
async def test_sum_literal_grouped_by_joined_dimension_binds_through_the_join():
    bq, db = _model("")
    slug = _golden_model_slug(bq)
    bq.logical_query.raw_query = f"SELECT SUM(1) AS n FROM {slug} GROUP BY country_name"
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    rows = sorted(r[0] for r in _run(sql))
    # UK rows: country 1 (2 rows) + country 3 (2 rows); FR: 1 row.
    assert rows == [1, 4]


@pytest.mark.asyncio
async def test_count_of_distinct_grain_combinations_matches_source():
    bq, db = _model("", has_complex_sql=True)
    slug = _golden_model_slug(bq)
    bq.logical_query.raw_query = (
        f"SELECT COUNT(1) FROM (SELECT 1 AS one FROM {slug} "
        f"GROUP BY country_name, region) t"
    )
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    names = {cid: name for cid, name in _COUNTRY}
    expected = len({(names[cid], region) for cid, _amt, region in _FACT})
    assert _run(sql) == [(expected,)]


@pytest.mark.asyncio
@pytest.mark.parametrize("definition, expected", [
    ('SELECT DISTINCT region FROM golden', [("r1",), ("r3",)]),
    ('SELECT region FROM golden GROUP BY region ORDER BY SUM(amount) DESC LIMIT 1', [("r1",)]),
    ('WITH ranked AS (SELECT old.region FROM old GROUP BY old.region '
     'ORDER BY SUM(old.amount) DESC LIMIT 1) SELECT region FROM ranked', [("r1",)]),
])
async def test_saved_set_report_context_binds_before_limited_membership(definition, expected):
    """Bug-11874: filtered saved SQL binds without inventing a model star."""
    from shared.saved_query import saved_query_over_model
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model

    relayed = saved_query_over_model(
        f"SELECT * FROM ({definition}) AS _sq LIMIT 3", "golden",
        model_filters=["country_name = 'UK'"],
    )
    template, db = _model("")
    shape = template.deployed_shape
    shape.semantic_programs = []
    shape.fact_groups = []
    with patch("src.semantic.binder._load_model", new=AsyncMock(return_value=template.model)), patch(
        "src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape),
    ):
        bound = await bind_query_to_model(parse_sql_to_ir(relayed, MODEL_ID), db)
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    assert _run(sql) == expected


@pytest.mark.asyncio
async def test_anchor_only_statement_keeps_the_anchor_substitution():
    bq, db = _model("", has_complex_sql=True)
    slug = _golden_model_slug(bq)
    bq.logical_query.raw_query = (
        f"SELECT COUNT(1) FROM (SELECT region FROM {slug} GROUP BY region) t"
    )
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    assert "demo" in sql and "country" not in sql.lower()
    assert _run(sql) == [(3,)]


@pytest.mark.asyncio
@pytest.mark.parametrize("shape,expected", [("sum", 22.0), ("count", 3)])
async def test_anchor_only_derivations_retain_population_defining_joins(shape, expected):
    """C6-F4: an unreferenced mandatory relation still defines the rows."""
    bq, db = _model("", has_complex_sql=True)
    db.joins[0].population_participation = "population_defining"
    _attach_deployed_shape(bq, db)
    slug = _golden_model_slug(bq)
    bq.logical_query.raw_query = (
        f"SELECT SUM(amount) FROM (SELECT amount FROM {slug}) q" if shape == "sum"
        else f"SELECT COUNT(*) FROM (SELECT 1 FROM {slug}) q"
    )
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    with patch(f"{__name__}._COUNTRY", _COUNTRY[:2]):
        assert _run(sql) == [(expected,)]


@pytest.mark.asyncio
async def test_anchor_shortcut_refuses_an_unresolvable_mandatory_population():
    """C6-F4: malformed mandatory endpoints cannot silently widen counts."""
    bq, db = _model("", has_complex_sql=True)
    db.joins[0].population_participation = "population_defining"
    db.joins[0].right_table_id = label_id("missing-table")
    _attach_deployed_shape(bq, db)
    bq.logical_query.raw_query = f"SELECT COUNT(*) FROM {_golden_model_slug(bq)}"
    with pytest.raises(SemanticBindingError, match="population"):
        await rewrite_for_source(bq, db, target_dialect="postgres")


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["country", "missing_owner"])
async def test_bug12393_complex_source_keeps_a_joined_rls_owner(owner):
    """RLS on an unprojected dimension constrains every model read, or refuses."""
    from src.routing.router import _inject_security_where
    from src.security import CompiledPredicate

    bq, db = _model("", has_complex_sql=True)
    slug = _golden_model_slug(bq)
    part = f"SELECT SUM(amount) AS s FROM {slug}"
    bq.logical_query.raw_query = (
        f"WITH a AS ({part}), b AS ({part}) SELECT a.s, b.s FROM a CROSS JOIN b"
    )
    owners = (("country_name", owner),)
    if owner == "missing_owner":
        with pytest.raises(SemanticBindingError):
            await rewrite_for_source(bq, db, target_dialect="postgres", security_column_owners=owners)
        return
    sql = await rewrite_for_source(bq, db, target_dialect="postgres", security_column_owners=owners)
    secured = _inject_security_where(sql, CompiledPredicate(
        sql_expression="\"country_name\" = 'UK'", active_rule_ids=("rule",),
        security_dimension_columns=("country_name",), security_column_owners=owners,
    ))
    assert _run(secured) == [(18.0, 18.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("relation_builds", [True, False])
async def test_bug13084_complex_source_keeps_a_persona_default_filter(relation_builds):
    """A persona default filter is a row predicate of the scoped model: advanced
    SQL reads only the rows it leaves, or is refused; it is never served by the
    anchor substitution, which would drop it."""
    from src.ir.logical_query import LogicalFilter

    bq, db = _model("", has_complex_sql=True)
    slug = _golden_model_slug(bq)
    part = f"SELECT SUM(amount) AS s FROM {slug}"
    bq.logical_query.raw_query = (
        f"WITH a AS ({part}), b AS ({part}) SELECT a.s, b.s FROM a CROSS JOIN b"
    )
    bq.resolved_filters.append(LogicalFilter(
        dimension_name="country_name", operator="eq", value="UK", mandatory=True,
    ))
    if relation_builds:
        assert _run(await rewrite_for_source(bq, db, target_dialect="postgres")) == [(18.0, 18.0)]
        return
    with patch("src.rewrite.model_relation.substitute_model_relation", AsyncMock(return_value=None)):
        with pytest.raises(SemanticBindingError, match="row scope"):
            await rewrite_for_source(bq, db, target_dialect="postgres")


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["amount_ytd", "renamed_amount"])
@pytest.mark.parametrize("body", ["named_select", "explicit_columns", "union"])
async def test_f05_cte_output_alias_does_not_bind_a_model_variant(alias, body):
    """Bug-12482: only the inner amount read is a model dependency; outer names are local."""
    variant = _meas("amount_ytd", source_column_id=label_id("c-amount"))
    variant.variant_kind = "ytd"
    raw = {
        "named_select": f"WITH q AS (SELECT amount AS {alias} FROM golden) SELECT {alias} FROM q",
        "explicit_columns": f"WITH q({alias}) AS (SELECT amount FROM golden) SELECT {alias} FROM q",
        "union": f"WITH q AS (SELECT amount AS {alias} FROM golden UNION ALL "
        f"SELECT amount AS {alias} FROM golden) SELECT {alias} FROM q",
    }[body]
    fixture, graph = _model(raw, measures=[variant], has_complex_sql=True)
    fixture.deployed_shape.semantic_programs = []
    fixture.deployed_shape.fact_groups = []
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model
    db = _PersonaGraphDB(
        tables=graph.tables, columns=graph.columns, dimensions=graph.dimensions,
        measures=graph.measures, joins=graph.joins, udas=graph.udas,
    )
    with patch("src.semantic.binder._load_model", AsyncMock(return_value=fixture.model)), patch(
        "src.semantic.binder.resolve_deployed_shape", AsyncMock(return_value=fixture.deployed_shape),
    ):
        bq = await bind_query_to_model(parse_sql_to_ir(raw, MODEL_ID), db)
    names, _dims, measures = referenced_model_fields(
        sqlglot.parse_one(raw), bq.deployed_shape, bq, preserve_reference_names=True,
    )
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    assert _run(sql) == [(row[1],) for row in _FACT] * (2 if body == "union" else 1)
    assert names == {"amount"}
    assert [measure.name for measure in measures] == ["amount"]


@pytest.mark.asyncio
async def test_f05_real_model_variant_still_refused_at_row_level():
    variant = _meas("amount_ytd", source_column_id=label_id("c-amount"))
    variant.variant_kind = "ytd"
    bq, db = _model(
        "SELECT amount_ytd FROM golden",
        measures=[variant], has_complex_sql=True,
    )
    bq.logical_query.from_tables = ["golden"]
    with pytest.raises(UnsupportedSQL, match="period-variant"):
        await rewrite_for_source(bq, db, target_dialect="postgres")


@pytest.mark.asyncio
async def test_f05_correlated_cte_alias_does_not_bind_a_model_variant():
    variant = _meas("amount_ytd", source_column_id=label_id("c-amount"))
    variant.variant_kind = "ytd"
    bq, db = _model(
        "WITH q AS (SELECT amount AS amount_ytd FROM golden) "
        "SELECT q.amount_ytd FROM q WHERE EXISTS "
        "(SELECT 1 FROM golden g WHERE g.amount = q.amount_ytd)",
        measures=[variant], has_complex_sql=True,
    )
    bq.logical_query.from_tables = ["golden"]
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    assert _run(sql) == [(row[1],) for row in _FACT]


@pytest.mark.asyncio
async def test_f05_nested_unqualified_derived_alias_is_not_a_model_variant():
    variant = _meas("amount_ytd", source_column_id=label_id("c-amount"))
    variant.variant_kind = "ytd"
    bq, db = _model(
        "SELECT amount FROM golden s WHERE EXISTS "
        "(SELECT amount_ytd FROM (SELECT amount AS amount_ytd FROM golden) q)",
        measures=[variant], has_complex_sql=True,
    )
    bq.logical_query.from_tables = ["golden"]
    tree = sqlglot.parse_one(bq.logical_query.raw_query, read="postgres")
    names, _dims, measures = referenced_model_fields(
        tree, bq.deployed_shape, bq, preserve_reference_names=True,
    )
    assert names == {"amount"}
    assert [measure.name for measure in measures] == ["amount"]
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    assert _run(sql) == [(row[1],) for row in _FACT]


def test_f05_unqualified_correlated_model_field_is_still_a_dependency():
    bq, _db = _model(
        "SELECT region FROM golden s WHERE EXISTS "
        "(SELECT 1 FROM (SELECT 1 AS x) q WHERE amount > 0)",
        has_complex_sql=True,
    )
    bq.logical_query.from_tables = ["golden"]
    names, _dims, measures = referenced_model_fields(
        sqlglot.parse_one(bq.logical_query.raw_query, read="postgres"),
        bq.deployed_shape, bq,
    )
    assert names == {"region", "amount"}
    assert [measure.name for measure in measures] == ["amount"]


def _publish_nested_star_quantity(bound, db):
    dimension = _dim("qty", source_column_id=label_id("c-qty"))
    db.dimensions.append(dimension)
    _attach_deployed_shape(bound, db)
    bound.deployed_shape.hidden_column_ids = {label_id("c-qty")}
    bound.deployed_shape.columns_by_id[str(label_id("c-qty"))]["hidden_reason"] = "join"


@pytest.mark.asyncio
@pytest.mark.parametrize("amount_name", ["amount", "Amount"])
@pytest.mark.parametrize("wrapper", ["derived", "cte"])
@pytest.mark.parametrize("input_dialect", ["postgres", "bigquery", "snowflake", "redshift", "spark", "tsql"])
async def test_nested_mixed_star_uses_bound_fields_and_keeps_explicit_field_once(
    amount_name, wrapper, input_dialect,
):
    """A nested model star must use the bound visible projection.

    The curation-hidden field ``qty`` is available by name. Expanding the
    star from the relation schema must therefore return
    the visible model fields followed by one ``qty`` value, with the same rows
    as the underlying joined source.
    """
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model

    model_fixture, db = _model("", has_complex_sql=True, amount_name=amount_name)
    _publish_nested_star_quantity(model_fixture, db)
    # This focused graph fixture predates the two empty published-declaration
    # lists read by the binder's current deployed-shape guard.
    model_fixture.deployed_shape.semantic_programs = []
    model_fixture.deployed_shape.fact_groups = []
    slug = _golden_model_slug(model_fixture)
    raw_query = (
        f"SELECT * FROM (SELECT *, qty FROM {slug}) x"
        if wrapper == "derived"
        else f"WITH x AS (SELECT *, qty FROM {slug}) SELECT * FROM x"
    )
    logical_query = parse_sql_to_ir(raw_query, model_fixture.model.id, input_dialect=input_dialect)
    assert logical_query.select_star is True
    assert logical_query.has_complex_sql is (wrapper == "cte")
    with patch(
        "src.semantic.binder._load_model",
        new=AsyncMock(return_value=model_fixture.model),
    ), patch(
        "src.semantic.binder.resolve_deployed_shape",
        new=AsyncMock(return_value=model_fixture.deployed_shape),
    ):
        bq = await bind_query_to_model(logical_query, AsyncMock(), include_hidden=False)
    assert [d.name for d in bq.resolved_dimensions] == ["country_name", "region"]
    assert [m.name for m in bq.resolved_measures] == [amount_name]
    assert bq.logical_query.has_complex_sql is True
    assert bq.has_passthrough_expressions is True
    from src.rewrite.model_relation import complex_statement_fields

    fields = complex_statement_fields(bq)
    assert fields is not None
    assert {d.name for d in fields[0]} == {"country_name", "region", "qty"}
    assert [m.name for m in fields[1]] == [amount_name]

    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    projection_names = [
        projection.alias_or_name
        for projection in sqlglot.parse_one(sql, read="postgres").expressions
    ]
    assert projection_names == ["*"]
    column_names, rows = _run(sql, include_columns=True)
    assert column_names == ["country_name", "region", amount_name, "qty"]
    assert rows == [
        ("UK", "r1", 10.0, 1),
        ("UK", "r1", 5.0, 1),
        ("FR", "r2", 7.0, 1),
        ("UK", "r3", 1.0, 1),
        ("UK", "r3", 2.0, 1),
    ]


@pytest.mark.asyncio
async def test_nested_star_over_an_admitted_relation_name_without_the_slug_prefix():
    """A relation name the binder admitted for the model (here a protocol
    alias that does not start with the slug) is the model in a nested star,
    as the slug is; the star is expanded over the bound visible projection."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model

    model_fixture, db = _model("", has_complex_sql=True)
    _publish_nested_star_quantity(model_fixture, db)
    model_fixture.deployed_shape.semantic_programs = []
    model_fixture.deployed_shape.fact_groups = []
    logical_query = parse_sql_to_ir(
        "WITH bi_orders AS (SELECT 999 AS qty) "
        "SELECT q.* FROM (SELECT m.*, m.qty FROM public.bi_orders m) q",
        model_fixture.model.id,
    )
    logical_query.relation_aliases = {"bi_orders": str(model_fixture.model.id)}
    with patch(
        "src.semantic.binder._load_model",
        new=AsyncMock(return_value=model_fixture.model),
    ), patch(
        "src.semantic.binder.resolve_deployed_shape",
        new=AsyncMock(return_value=model_fixture.deployed_shape),
    ):
        bq = await bind_query_to_model(logical_query, AsyncMock(), include_hidden=False)
    assert bq.logical_query.has_complex_sql is True
    assert [d.name for d in bq.resolved_dimensions] == ["country_name", "region"]

    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    column_names, rows = _run(sql, include_columns=True)
    assert column_names == ["country_name", "region", "amount", "qty"]
    assert len(rows) == len(_FACT)


@pytest.mark.asyncio
async def test_repeated_model_sources_expand_qualified_stars_and_keep_named_field():
    """Alias-qualified stars retain both bound model scopes and the named field."""
    bq, db = _model("", has_complex_sql=True)
    bq.resolved_measures = [_meas("amount", source_column_id=label_id("c-amount"))]
    slug = _golden_model_slug(bq)
    bq.logical_query.raw_query = (
        "SELECT * FROM ("
        f"SELECT a.*, b.*, a.qty FROM {slug} a JOIN {slug} b "
        "ON a.region = b.region) x"
    )

    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    column_names, rows = _run(sql, include_columns=True)
    model_rows = [
        (dict(_COUNTRY)[country_id], region, amount, 1)
        for country_id, amount, region in _FACT
    ]
    expected = [
        (a[0], a[1], a[2], b[0], b[1], b[2], a[3])
        for a in model_rows
        for b in model_rows
        if a[1] == b[1]
    ]

    assert column_names == [
        "country_name", "region", "amount",
        "country_name:1", "region:1", "amount:1", "qty",
    ]
    assert len(rows) == 9
    assert sorted(rows) == sorted(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("outer, expected", [("COUNT(*)", 5), ("SUM(amount)", 25.0)])
async def test_cte_model_star_carries_bound_projection_for_outer_reduction(outer, expected):
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model

    fixture, db = _model("", has_complex_sql=True)
    fixture.deployed_shape.semantic_programs = []
    fixture.deployed_shape.fact_groups = []
    query = parse_sql_to_ir(
        f"WITH x AS (SELECT * FROM {_golden_model_slug(fixture)}) SELECT {outer} FROM x",
        fixture.model.id,
    )
    with patch("src.semantic.binder._load_model", AsyncMock(return_value=fixture.model)), patch(
        "src.semantic.binder.resolve_deployed_shape", AsyncMock(return_value=fixture.deployed_shape),
    ):
        bound = await bind_query_to_model(query, db)
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    assert _run(sql) == [(expected,)]


@pytest.mark.asyncio
async def test_count_star_does_not_enter_projection_star_expansion():
    bq, db = _model("", has_complex_sql=True)
    slug = _golden_model_slug(bq)
    bq.logical_query.raw_query = f"SELECT COUNT(*) FROM {slug}"

    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    assert _run(sql) == [(5,)]


@pytest.mark.asyncio
async def test_calculated_measure_inside_a_subquery_is_refused():
    ratio = _meas("ratio", source_column_id=None)
    ratio.measure_type = "calculated"
    ratio.expression = 'safe_div(measure("amount"), measure("amount"))'
    bq, db = _model("", measures=[ratio], has_complex_sql=True)
    slug = _golden_model_slug(bq)
    # The enclosing query READS the calculated measure row-level: still refused.
    # (A calculated measure that is only carried through a derived table and
    # never read is pruned and served; see the Power BI test below.)
    bq.logical_query.raw_query = (
        f"SELECT MAX(t.ratio) FROM (SELECT country_name, ratio FROM {slug}) t"
    )
    with pytest.raises(UnsupportedSQL, match="calculated measure"):
        await rewrite_for_source(bq, db, target_dialect="postgres")


@pytest.mark.asyncio
@pytest.mark.parametrize("rows_alias", ['"rows"', '"rows"("country_name")'])
async def test_power_bi_filter_fold_prunes_unread_calculated_measures(rows_alias):
    """Owner Power BI DirectQuery test 2026-09-30: a filter step folds as
    ``SELECT dims, SUM(m) FROM (SELECT <every model column> FROM model WHERE f)``.
    The inner projection carries every calculated measure although the outer
    query reads none; it was refused ("'account_balance' is a calculated
    measure ..."). The unread columns are pruned; the sums are exact, also
    when a partial column alias list names only the first position."""
    ratio = _meas("ratio", source_column_id=None)
    ratio.measure_type = "calculated"
    ratio.expression = 'safe_div(measure("amount"), measure("amount"))'
    bq, db = _model("", measures=[ratio], has_complex_sql=True)
    slug = _golden_model_slug(bq)
    bq.logical_query.raw_query = (
        'select "_"."country_name", "_"."a0" from ( '
        'select "rows"."country_name" as "country_name", '
        'sum(cast("rows"."amount" as decimal)) as "a0" from ( '
        f'select "_"."country_name", "_"."region", "_"."amount", "_"."ratio" '
        f'from {slug} "_" where "_"."region" = \'r1\' '
        ') ' + rows_alias + ' group by "country_name" ) "_" where not "_"."a0" is null'
    )
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    assert "ratio" not in sql.lower()
    # Region r1 rows are both country 1 (UK): 10 + 5.
    assert sorted(_run(sql)) == [("UK", 15.0)]


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("join", [
    "NATURAL JOIN (SELECT 7 AS net_amount) p",
    "JOIN (SELECT 7 AS net_amount) p USING (net_amount)",
], ids=["natural", "using"])
@pytest.mark.parametrize(("count", "alias"), [
    ("COUNT(*)", "q(member)"),
    ("COUNT(q.sort_key)", "q"),
], ids=["alias-list", "no-alias-list"])
async def test_pruning_keeps_implicit_join_keys(join, count, alias):
    """NATURAL and USING joins match on output names no column expression
    mentions; pruning must not drop them from a derived table."""
    import asyncpg
    from sqlalchemy.engine import make_url
    from shared.tests.real_pg import require_real_pg_urls

    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(make_url(url).set(drivername="postgresql").render_as_string(hide_password=False))
    try:
        await conn.execute("CREATE TEMP TABLE sales(country_id integer, amount numeric, region text)")
        await conn.executemany("INSERT INTO sales VALUES ($1, $2, $3)", _FACT)
        await conn.execute("CREATE TEMP VIEW golden AS "
                           "SELECT country_id AS sort_key, amount AS net_amount FROM sales")
        statement = (f"SELECT {count} AS result "
                     f"FROM (SELECT sort_key, net_amount FROM golden) {alias} {join}")
        # Only the row with net_amount 7 matches.
        assert [tuple(row) for row in await conn.fetch(statement)] == [(1,)]
        bound, db = await _bind_model_query(statement, source_schema="pg_temp")
        sql = await rewrite_for_source(bound, db, target_dialect="postgres")
        assert [tuple(row) for row in await conn.fetch(sql)] == [(1,)]
    finally:
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier_join", [
    "JOIN (SELECT 1 AS ratio) r USING (ratio)",
    "NATURAL JOIN (SELECT 1 AS ratio) r",
], ids=["using", "natural"])
@pytest.mark.parametrize("q_alias", ["q", "q(country_name)"])
async def test_implicit_join_keeps_only_its_own_inputs(earlier_join, q_alias):
    """An implicit join reads only the inputs before it: a derived table
    joined after it still drops its unread calculated measure."""
    ratio = _meas("ratio", source_column_id=None)
    ratio.measure_type = "calculated"
    ratio.expression = 'safe_div(measure("amount"), measure("amount"))'
    bq, db = _model("", measures=[ratio], has_complex_sql=True)
    slug = _golden_model_slug(bq)
    bq.logical_query.raw_query = (
        f"SELECT q.country_name, SUM(q.amount) AS result "
        f"FROM (SELECT 1 AS ratio) p {earlier_join} "
        f"CROSS JOIN (SELECT country_name, amount, ratio FROM {slug} "
        f"WHERE region = 'r1') {q_alias} GROUP BY q.country_name"
    )
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    # Region r1 rows are both country 1 (UK): 10 + 5.
    assert sorted(_run(sql)) == [("UK", 15.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", [
    "WHERE EXISTS (SELECT q.* FROM (SELECT 1 AS x) q)",
    "NATURAL JOIN (SELECT 'UK' AS country_name) r",
], ids=["reused-whole-row-name", "natural-join"])
@pytest.mark.parametrize("q_alias", ["q", "q(country_name)"])
@pytest.mark.parametrize("read_only", [False, True], ids=["execute", "explain"])
async def test_kept_unread_calculated_measure_is_refused_with_rewrite_advice(tail, q_alias, read_only):
    """Pruning keeps every column of a derived table in a NATURAL join or
    read as a whole row under a name a nested query reuses. An unread
    calculated measure there is refused, never served with a wrong value:
    execute and explain answer the typed feature_not_supported error that
    clients translate, with the advice on how to rewrite the query."""
    ratio = _meas("ratio", source_column_id=None)
    ratio.measure_type = "calculated"
    ratio.expression = 'safe_div(measure("amount"), measure("amount"))'
    bq, db = _model("", measures=[ratio], has_complex_sql=True)
    slug = _golden_model_slug(bq)
    bq.logical_query.raw_query = (
        f"SELECT q.country_name, SUM(q.amount) AS result "
        f"FROM (SELECT country_name, amount, ratio FROM {slug} "
        f"WHERE region = 'r1') {q_alias} {tail} GROUP BY q.country_name"
    )

    async def route_through_the_source_rewrite(bound, db, **_kwargs):
        await rewrite_for_source(bound, db, target_dialect="postgres")
        raise AssertionError("the query must be refused before any route is chosen")

    preparation = types.SimpleNamespace(bound=bq, persona=None, compiled_rls=None)
    body = types.SimpleNamespace(force_route=None, canonical_sql=False)
    with patch("src.routing.router.route_query", route_through_the_source_rewrite):
        with pytest.raises(HTTPException) as refused:
            await routes._route_prepared_query(
                preparation, body, db, principal=None,
                user_identity="u", tenant_id="t", read_only=read_only,
            )
    assert refused.value.status_code == 422
    detail = refused.value.detail
    assert detail["error_type"] == "feature_not_supported"
    assert detail["sqlstate"] == "0A000"
    assert "'ratio' is a calculated measure" in detail["message"]
    assert "remove it from the inner subquery" in detail["message"]
    assert "rename a subquery name that a nested query reuses" in detail["message"]


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("alias, where", [
    ("q(member)", ""),
    ("q", "WHERE q.first_value IS NULL"),
], ids=["alias-list", "no-alias-list"])
async def test_pruning_keeps_whole_row_reads(alias, where):
    """``(q.*) IS NULL`` reads every output of q; pruning one changes the row
    it tests."""
    import asyncpg
    from sqlalchemy.engine import make_url
    from shared.tests.real_pg import require_real_pg_urls

    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(make_url(url).set(drivername="postgresql").render_as_string(hide_password=False))
    try:
        await conn.execute("CREATE TEMP TABLE sales(country_id integer, amount numeric, region text)")
        await conn.executemany("INSERT INTO sales VALUES ($1, $2, $3)", _FACT)
        await conn.execute("CREATE TEMP VIEW golden AS "
                           "SELECT country_id AS sort_key, amount AS net_amount FROM sales")
        statement = ("SELECT COUNT(*) FILTER (WHERE (q.*) IS NULL) AS result "
                     "FROM (SELECT NULL AS first_value, sort_key FROM golden "
                     f"WHERE sort_key > 0) {alias} {where}")
        # Every row has a non-null sort_key, so no whole row is null.
        assert [tuple(row) for row in await conn.fetch(statement)] == [(0,)]
        bound, db = await _bind_model_query(statement, source_schema="pg_temp")
        sql = await rewrite_for_source(bound, db, target_dialect="postgres")
        assert [tuple(row) for row in await conn.fetch(sql)] == [(0,)]
    finally:
        await conn.close()


@pytest.mark.parametrize("sql, expected", [
    # Never touched: CTEs (sqlglot's own pruner reduced this one to MAX(1)).
    ("WITH r AS (SELECT region, SUM(revenue) OVER () AS total, ROW_NUMBER() OVER "
     "(ORDER BY revenue) AS rn FROM sales) SELECT region, total FROM r WHERE rn <= 3",
     "WITH r AS (SELECT region, SUM(revenue) OVER () AS total, ROW_NUMBER() OVER "
     "(ORDER BY revenue) AS rn FROM sales) SELECT region, total FROM r WHERE rn <= 3"),
    # Unqualified columns over two sources: ambiguous, left alone.
    ("SELECT a, b FROM (SELECT a, x FROM m) s JOIN (SELECT b, y FROM n) u ON s.a = u.b",
     "SELECT a, b FROM (SELECT a, x FROM m) AS s JOIN (SELECT b, y FROM n) AS u ON s.a = u.b"),
    # Qualified columns: each side keeps what is read.
    ("SELECT s.a, u.b FROM (SELECT a, x FROM m) s JOIN (SELECT b, y FROM n) u ON s.a = u.b",
     "SELECT s.a, u.b FROM (SELECT a FROM m) AS s JOIN (SELECT b FROM n) AS u ON s.a = u.b"),
    # DISTINCT and * change meaning if pruned: left alone.
    ("SELECT a FROM (SELECT DISTINCT a, b FROM m) t",
     "SELECT a FROM (SELECT DISTINCT a, b FROM m) AS t"),
    ("SELECT * FROM (SELECT a, b FROM m) t", "SELECT * FROM (SELECT a, b FROM m) AS t"),
    # A column read in WHERE is kept (so a calculated one is still refused).
    ("SELECT a FROM (SELECT a, ratio FROM m) t WHERE ratio > 1",
     "SELECT a FROM (SELECT a, ratio FROM m) AS t WHERE ratio > 1"),
    # A column alias list renames projections by position: the aliased prefix
    # is kept, so a later output keeps its name and a renamed one its value.
    ("SELECT q.trailing FROM (SELECT first_col, second_col AS trailing FROM sales) q(member)",
     "SELECT q.trailing FROM (SELECT first_col, second_col AS trailing FROM sales) AS q(member)"),
    ("SELECT q.member FROM (SELECT first_col, member FROM sales) q(member)",
     "SELECT q.member FROM (SELECT first_col, member FROM sales) AS q(member)"),
    # An unread projection after the aliased prefix is still pruned.
    ("SELECT q.member, q.amount FROM (SELECT first_col, region, amount, ratio FROM sales) q(member)",
     "SELECT q.member, q.amount FROM (SELECT first_col, amount FROM sales) AS q(member)"),
    # COUNT(*) does not read a derived table's whole row.
    ("SELECT COUNT(*) FROM (SELECT a, b FROM m) q WHERE q.a > 0",
     "SELECT COUNT(*) FROM (SELECT a FROM m) AS q WHERE q.a > 0"),
    # Its own derived tables are still pruned.
    ("SELECT q.member FROM (SELECT t.a FROM (SELECT a, b FROM m) t) q(member)",
     "SELECT q.member FROM (SELECT t.a FROM (SELECT a FROM m) AS t) AS q(member)"),
])
def test_derived_table_pruning_is_conservative(sql, expected):
    from src.rewrite.model_relation import parse_passthrough

    assert parse_passthrough(sql, "postgres").sql(dialect="postgres") == expected


@pytest.mark.parametrize("amounts", [[], [10, 20, 30]])
def test_pruning_preserves_outer_aggregate_cardinality(amounts):
    """Bug-10726: an unused aggregate can still determine derived row count.

    Test escape: projection-pruning checks covered ordinary row projections but
    did not preserve the cardinality supplied by an unused aggregate.
    Guard: the parsed-and-pruned statement still returns the same one row for
    empty and populated sources. Tier: T3 (wrong row count / dropped result).
    """
    from src.rewrite.model_relation import parse_passthrough

    raw = (
        "SELECT q.x FROM ("
        "SELECT 1 AS x, SUM(amount) AS unused FROM bank"
        ") q"
    )
    tree = parse_passthrough(raw, "postgres")
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE bank (amount INTEGER)")
        conn.executemany("INSERT INTO bank VALUES (?)", [(amount,) for amount in amounts])
        rows = conn.execute(tree.sql(dialect="sqlite")).fetchall()
    finally:
        conn.close()

    assert rows == [(1,)]


def test_pruning_keeps_correlated_derived_column_reads():
    """Bug-10726: correlated subqueries can read otherwise-unused outputs."""
    from src.rewrite.model_relation import parse_passthrough

    raw = (
        "SELECT q.region FROM (SELECT region, 5 AS dependency FROM bank) q "
        "WHERE EXISTS (SELECT 1 FROM bank lookup "
        "WHERE lookup.amount = q.dependency)"
    )
    tree = parse_passthrough(raw, "postgres")
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE bank (region TEXT, amount INTEGER)")
        conn.executemany(
            "INSERT INTO bank VALUES (?, ?)", [("EU", 5), ("US", 5)],
        )
        rows = conn.execute(tree.sql(dialect="sqlite")).fetchall()
    finally:
        conn.close()

    assert sorted(rows) == [("EU",), ("US",)]


def test_pruning_keeps_projection_ordinals_used_by_group_and_order():
    """Bug-10726: dropping an inner item cannot renumber GROUP/ORDER terms."""
    from src.rewrite.model_relation import parse_passthrough

    raw = (
        "SELECT q.region FROM ("
        "SELECT amount AS sort_key, region FROM bank "
        "GROUP BY 1, 2 ORDER BY 1"
        ") q"
    )
    tree = parse_passthrough(raw, "postgres")
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE bank (amount INTEGER, region TEXT)")
        conn.executemany(
            "INSERT INTO bank VALUES (?, ?)",
            [(2, "US"), (1, "EU"), (1, "EU")],
        )
        rows = conn.execute(tree.sql(dialect="sqlite")).fetchall()
    finally:
        conn.close()

    assert rows == [("EU",), ("US",)]


def test_pruning_retains_nontrivial_row_projection_expressions():
    """Bug-10726: a function projection can change derived row cardinality."""
    from sqlglot import exp
    from src.rewrite.model_relation import parse_passthrough

    tree = parse_passthrough(
        "SELECT q.x FROM (SELECT 1 AS x, "
        "UNNEST(ARRAY[1, 2, 3]) AS unused FROM bank) q",
        "postgres",
    )
    body = next(tree.find_all(exp.Subquery)).this
    projection = body.expressions[1]
    if isinstance(projection, exp.Alias):
        projection = projection.this

    assert len(body.expressions) == 2
    assert not isinstance(
        projection, (exp.Column, exp.Literal, exp.Null, exp.Boolean),
    )


@pytest.mark.parametrize(
    ("fields", "wording"),
    [
        ({"source_column_id": label_id("c-amount")}, None),
        ({"user_defined_attribute_id": label_id("uda-net")}, None),
        ({"source_column_id": label_id("c-amount"), "variant": "ytd"}, "a period-variant measure"),
        ({"user_defined_attribute_id": label_id("uda-net"), "variant": "ytd"}, "a period-variant measure"),
        ({"measure_type": "calculated"}, "a calculated measure"),
        ({"measure_type": "composite"}, "a composite measure"),
    ],
)
def test_row_level_refusal_names_the_property_that_causes_it(fields, wording):
    """A plain measure is never called calculated, whatever its backing; each
    refusal names the measure's own derivation or time property (Bug-10968)."""
    from src.rewrite.model_relation import row_level_unsupported

    fields = dict(fields)
    variant = fields.pop("variant", None)
    measure = _meas("amount", **fields)
    if variant:
        measure.variant_kind = variant
        measure.variant_of_measure_id = label_id("m-base")
    assert row_level_unsupported(measure) == wording


@pytest.mark.asyncio
@pytest.mark.parametrize("slug,table_alias", [
    ("_sales", "orders"),
    ("sales__uk", "orders"),
    ("__sales__uk__", "_ord__ers_"),
])
@pytest.mark.parametrize("field", ["amount", "value"])
@pytest.mark.parametrize("transport_aliases", [False, True])
async def test_normalized_adapter_relations_read_the_bound_model_source(
    slug, table_alias, field, transport_aliases,
):
    """Bug-11953: a source table with the adapter's spelling must never serve.

    Same-name `amount` uses anchor substitution; renamed `value` uses the
    projected model relation. The real binder must carry exactly the same
    validated model identity to both consumers, with or without gateway hints.
    """
    from shared.catalog_naming import jdbc_adapter_relation_name
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model
    from conftest import deployed_shape_from_rows

    adapter = jdbc_adapter_relation_name(slug, table_alias)
    table = _tbl(label_id("t-orders"), "demo.configured_orders", table_alias)
    column = _col(label_id("c-amount"), label_id("t-orders"), "amount", data_type="numeric")
    dimension = _dim(field, source_column_id=label_id("c-amount"))
    db = _PersonaGraphDB(tables=[table], columns=[column], dimensions=[dimension], measures=[], joins=[], udas=[])
    model = types.SimpleNamespace(id=MODEL_ID, slug=slug, display_name="Sales", deployed_version_id="v1", status="active", aggregations_enabled=True)
    shape = deployed_shape_from_rows(tables=[table], columns=[column], joins=[], udas=[], measures=[], dimensions=[dimension])
    shape.semantic_programs = []
    shape.fact_groups = []
    sql = f'SELECT "{field}", ROW_NUMBER() OVER () AS row_number FROM "{adapter}"'
    query = parse_sql_to_ir(sql, MODEL_ID, input_dialect="postgres")
    if transport_aliases:
        query.relation_aliases = {adapter: str(model.id)}
    with patch("src.semantic.binder._load_model", AsyncMock(return_value=model)), patch(
        "src.semantic.binder.resolve_deployed_shape", AsyncMock(return_value=shape),
    ):
        bound = await bind_query_to_model(query, db)
    rewritten = await rewrite_for_source(bound, db, target_dialect="postgres")
    with sqlite3.connect(":memory:") as source:
        source.execute("ATTACH DATABASE ':memory:' AS demo")
        source.execute("CREATE TABLE demo.configured_orders (amount numeric)")
        source.execute("INSERT INTO demo.configured_orders VALUES (10)")
        source.execute(f'CREATE TABLE "{adapter}" ("{field}" numeric)')
        source.execute(f'INSERT INTO "{adapter}" VALUES (999)')
        assert source.execute(sqlglot.transpile(rewritten, read="postgres", write="sqlite")[0]).fetchall() == [(10, 1)]
    assert bound.logical_query.relation_aliases[adapter] == str(model.id)
