"""A UDA that uses another UDA renders with physical columns only (Bug-10639).

The deployed graph carries every UDA's expression with the UDAs it names put
in their place, so each renderer that reads ``uda.expression`` from the graph
qualifies real columns; a cycle reaches the renderers as an invalid UDA.
"""
from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
import sqlglot
from sqlglot import exp

from src.rewrite.table_resolution import _build_graph_from_snapshot
from src.rewrite.uda import _render_uda_expression

MODEL_ID = uuid.uuid4()
TABLE = uuid.uuid4()


def _graph(udas):
    return _build_graph_from_snapshot(
        {
            "tables": [{"id": str(TABLE), "physical_name": "demo.payments", "alias": "p"}],
            "columns": [{
                "id": str(uuid.uuid4()), "model_table_id": str(TABLE),
                "column_name": "business_date", "data_type": "date",
            }],
            "joins": [],
            "user_defined_attributes": [
                {"id": str(uuid.uuid4()), "table_id": str(TABLE), "name": n,
                 "expression": e, "output_data_type": "integer", "validated": True}
                for n, e in udas
            ],
        },
        MODEL_ID,
    )[3]


def _by_name(udas):
    return {u.name: u for u in udas.values()}


def test_a_uda_using_udas_renders_their_expressions_on_real_columns():
    udas = _by_name(_graph([
        ("d_year", "EXTRACT(YEAR FROM business_date)"),
        ("d_month", "EXTRACT(MONTH FROM Business_Date)"),
        ("d_ym", "d_year * 100 + d_month"),
    ]))
    sql = _render_uda_expression(
        expression=udas["d_ym"].expression, table_alias="base", target_dialect="postgres",
    )
    assert "d_year" not in sql and "d_month" not in sql
    assert sql.count('"base"."business_date"') == 2
    # An attribute that names no other attribute is the very same text.
    assert udas["d_year"].expression == "EXTRACT(YEAR FROM business_date)"


def test_a_reference_cycle_reaches_the_renderers_as_an_invalid_uda():
    udas = _by_name(_graph([("a", "b + 1"), ("b", "a + 1")]))
    assert udas["a"].validated is False
    assert "cycle" in udas["a"].validation_error


@pytest.mark.parametrize("dialect", ["postgres", "bigquery", "spark", "tsql"])
def test_repeated_uda_render_reuses_only_identical_expression_alias_and_dialect(dialect):
    """Bug-11137: reuse syntax work; each changed input gets its own SQL."""
    clear = getattr(_render_uda_expression, "cache_clear", lambda: None)
    clear()
    parser = sqlglot.parse_one
    try:
        with patch("src.rewrite.uda.sqlglot.parse_one", wraps=parser) as parse:
            inputs = dict(expression="EXTRACT(YEAR FROM business_date) + 11",
                          table_alias="first_scope", target_dialect=dialect)
            repeated = [_render_uda_expression(**inputs) for _ in range(4)]
            other_alias = _render_uda_expression(**{**inputs, "table_alias": "other_scope"})
            other_expression = _render_uda_expression(**{
                **inputs, "expression": "EXTRACT(YEAR FROM business_date) + 22",
            })
            other_dialect = "bigquery" if dialect != "bigquery" else "tsql"
            other_language = _render_uda_expression(**{**inputs, "target_dialect": other_dialect})
            assert parse.call_count == 4
        assert len(set(repeated)) == 1
        assert {c.table for c in parser(repeated[0], read=dialect).find_all(exp.Column)} == {"first_scope"}
        assert {c.table for c in parser(other_alias, read=dialect).find_all(exp.Column)} == {"other_scope"}
        assert {c.table for c in parser(other_language, read=other_dialect).find_all(exp.Column)} == {"first_scope"}
        assert "11" in {literal.this for literal in parser(repeated[0], read=dialect).find_all(exp.Literal)}
        assert "22" in {literal.this for literal in parser(other_expression, read=dialect).find_all(exp.Literal)}
    finally:
        clear()


def test_undeployed_persona_star_resolves_uda_references_expanded():
    """An undeployed model's persona ``SELECT *`` resolves its UDAs through the
    same expanded model graph as every other renderer (Bug-10639 leftover), so
    a UDA built on another UDA reaches the source as physical columns."""
    import asyncio
    import types
    from unittest.mock import MagicMock

    from shared.db.models import ModelColumn, ModelTable, UserDefinedAttribute
    from src.rewrite.snapshot_graph_resolvers import resolve_udas_by_id

    model_id, table_id = uuid.uuid4(), uuid.uuid4()
    table = ModelTable(id=table_id, model_id=model_id, physical_name="demo.payments", alias="p")
    column = ModelColumn(id=uuid.uuid4(), model_table_id=table_id, column_name="business_date")
    year = UserDefinedAttribute(id=uuid.uuid4(), model_id=model_id, table_id=table_id,
                                name="d_year", expression="EXTRACT(YEAR FROM business_date)")
    ym = UserDefinedAttribute(id=uuid.uuid4(), model_id=model_id, table_id=table_id,
                              name="d_ym", expression="d_year * 100")
    rows = {"model_columns": [column], "user_defined_attributes": [year, ym],
            "model_tables": [table], "joins": []}

    async def _execute(stmt, *_a, **_k):
        name = stmt.get_final_froms()[0].name
        result = MagicMock()
        result.scalars.return_value.all.return_value = list(rows.get(name, []))
        return result

    db = types.SimpleNamespace(execute=_execute)
    model = types.SimpleNamespace(id=model_id, deployed_version_id=None, deploy_epoch=0)
    resolved = asyncio.run(resolve_udas_by_id(model, db, {ym.id}))
    assert "d_year" not in resolved[ym.id].expression
    assert "business_date" in resolved[ym.id].expression
    assert ym.expression == "d_year * 100"  # the live row is never modified
