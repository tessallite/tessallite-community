"""Selected alias binding for star and no-column source paths."""
from __future__ import annotations

import importlib
import sqlite3
from collections import Counter
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlglot import exp, parse_one

from conftest import deployed_shape_from_rows
from src.ir.logical_query import BoundQuery, LogicalQuery, SemanticBindingError

source_sql = importlib.import_module("src.rewrite.source_sql")
snapshot_graph = importlib.import_module("src.rewrite.snapshot_graph_resolvers")
pytestmark = pytest.mark.unit
MODEL_ID = uuid4()


def _table(*, alias: str, alias_of_table_id=None):
    return SimpleNamespace(
        id=uuid4(), model_id=MODEL_ID, source_id=uuid4(), name="sales",
        physical_name="public.sales", table_type="fact",
        alias_of_table_id=alias_of_table_id, alias=alias,
    )


def _column(table, name: str, data_type: str | None = "NUMERIC"):
    return SimpleNamespace(
        id=uuid4(), model_table_id=table.id, column_name=name,
        data_type=data_type,
    )


def _bound(
    *,
    canonical_table,
    occurrence_table,
    measure=None,
    select_star=False,
    persona_narrowed_star=False,
    count_star=False,
):
    if count_star:
        selected_measures = [SimpleNamespace(
            id=uuid4(), name="__row_count", source_column_id=None,
            measure_type="count_star", user_defined_attribute_id=None,
        )]
    else:
        selected_measures = [measure] if measure is not None else []
    lq = LogicalQuery(
        model_id=MODEL_ID, protocol="jdbc",
        raw_query="SELECT * FROM sales" if select_star else "SELECT COUNT(*) FROM sales",
        requested_measures=[m.name for m in selected_measures],
        requested_dimensions=[], filters=[], grain=[], order_by=[], limit=None,
        offset=None, query_fingerprint="phase3-alias-star", from_tables=["sales"],
        select_star=select_star,
        select_expressions=[SimpleNamespace(
            classification="literal", agg_function="count", alias="count",
        )] if count_star else [],
        composed_fact_group_id=uuid4(),
    )
    bound = BoundQuery(
        logical_query=lq,
        model=SimpleNamespace(
            id=MODEL_ID, slug="sales", deployed_version_id=None,
        ),
        resolved_measures=selected_measures,
        resolved_dimensions=[], resolved_filters=[],
        resolved_dimensions_by_name={},
    )
    bound.persona_narrowed_star = persona_narrowed_star
    bound.deployed_shape = SimpleNamespace(fact_groups=[{
        "id": lq.composed_fact_group_id,
        "table_bindings": [{"model_table_id": occurrence_table.id}],
    }])
    return bound


def _graph(monkeypatch, canonical, occurrence, columns):
    fixture_tables = {str(row.id): row for row in [canonical, occurrence]}
    fixture_columns = list(columns)
    for column in fixture_columns:
        parent = getattr(fixture_tables[str(column.model_table_id)], "alias_of_table_id", None)
        if parent is not None and not hasattr(column, "alias_of_column_id"):
            source = next(c for c in fixture_columns if str(c.model_table_id) == str(parent) and c.column_name == column.column_name)
            column.alias_of_column_id = source.id

    tables = {canonical.id: canonical, occurrence.id: occurrence}
    by_id = {column.id: column for column in columns}

    async def _load(_bound, _db, _uda_ids):
        return dict(tables), [], dict(by_id), {}

    monkeypatch.setattr(source_sql, "_load_model_graph", _load)
    monkeypatch.setattr(snapshot_graph, "resolve_base_table", _resolve_base(canonical))
    monkeypatch.setattr(
        snapshot_graph, "resolve_all_tables", _resolve_all(list(tables.values()))
    )
    monkeypatch.setattr(
        snapshot_graph, "resolve_columns_by_id",
        _resolve_columns(by_id),
    )
    monkeypatch.setattr(
        snapshot_graph, "resolve_udas_by_id",
        _resolve_udas,
    )


def _resolve_base(table):
    async def _resolve(*_args, **_kwargs):
        return table
    return _resolve


def _resolve_all(tables):
    async def _resolve(*_args, **_kwargs):
        return list(tables)
    return _resolve


def _resolve_columns(columns):
    async def _resolve(_model, _db, ids, **_kwargs):
        return {column_id: columns[column_id] for column_id in ids if column_id in columns}
    return _resolve


async def _resolve_udas(*_args, **_kwargs):
    return {}


def _group_bound(bound):
    return bound


@pytest.mark.asyncio
async def test_persona_star_uses_selected_alias_table_and_column(monkeypatch):
    canonical = _table(alias="sales")
    occurrence = _table(alias="sales_shipments", alias_of_table_id=canonical.id)
    occurrence.source_id = canonical.source_id
    canonical_amount = _column(canonical, "amount")
    occurrence_amount = _column(occurrence, "amount")
    _graph(monkeypatch, canonical, occurrence, [canonical_amount, occurrence_amount])
    measure = SimpleNamespace(name="amount", source_column_id=canonical_amount.id)
    bound = _bound(
        canonical_table=canonical, occurrence_table=occurrence,
        measure=measure, select_star=True, persona_narrowed_star=True,
    )

    sql = await source_sql._build_persona_star_sql(
        bound, object(), "postgresql", "postgres",
    )

    assert sql == (
        'SELECT "sales_shipments"."amount" '
        'FROM "public"."sales" AS "sales_shipments"'
    )
    assert '"sales"."amount"' not in sql
    assert bound.source_evidence.join_ids == []


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["bigquery", "spark", "tsql", "redshift"])
@pytest.mark.parametrize("typed", [True, False], ids=["typed", "unresolved"])
async def test_persona_star_renders_uda_with_selected_source_types(dialect, typed):
    if dialect == "redshift":
        names = ("region_code", "branch_code")
        expression = "concat(region_code, '-', branch_code)"
        source_type = "VARCHAR(20)"
        rows = [("EU", None), (None, "NW"), ("", ""), (None, None)]
        expected = [("EU-",), ("-NW",), ("-",), ("-",)]
        refusal = None   # CONCAT writes each argument as text whether or not its type is known
    else:
        names = ("amount", "discount")
        expression = "amount - discount"
        source_type = "NUMERIC"
        rows = [(20, 3), (3, 20), (None, 2)]
        expected = [(17,), (-17,), (None,)]
        refusal = "subtraction with unresolved operand types"

    table = _table(alias="sales")
    uda = SimpleNamespace(id=uuid4(), table_id=table.id, name="calculated", expression=expression)
    columns = [_column(table, name, source_type if typed else None) for name in names]
    bound = _bound(
        canonical_table=table, occurrence_table=table,
        measure=SimpleNamespace(name=uda.name, user_defined_attribute_id=uda.id),
        select_star=True, persona_narrowed_star=True,
    )
    bound.model.deployed_version_id = uuid4()
    shape = deployed_shape_from_rows(tables=[table], columns=columns, udas=[uda])
    shape.fact_groups = bound.deployed_shape.fact_groups
    bound.deployed_shape = shape

    if not typed and refusal:
        with pytest.raises(SemanticBindingError, match=refusal):
            await source_sql.rewrite_for_source(bound, object(), target_dialect=dialect)
        return

    sql = await source_sql.rewrite_for_source(bound, object(), target_dialect=dialect)
    compiled = parse_one(sql, read=dialect).sql(dialect="sqlite")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("ATTACH DATABASE ':memory:' AS public")
        db.execute(f"CREATE TABLE public.sales ({names[0]} {source_type}, {names[1]} {source_type})")
        db.executemany("INSERT INTO public.sales VALUES (?, ?)", rows)
        result = db.execute(compiled)
        assert [field[0] for field in result.description] == ["calculated"]
        assert Counter(result.fetchall()) == Counter(expected)


@pytest.mark.asyncio
async def test_population_star_uses_selected_alias_occurrence(monkeypatch):
    canonical = _table(alias="sales")
    occurrence = _table(alias="sales_shipments", alias_of_table_id=canonical.id)
    occurrence.source_id = canonical.source_id
    canonical_amount = _column(canonical, "amount")
    occurrence_amount = _column(occurrence, "amount")
    _graph(monkeypatch, canonical, occurrence, [canonical_amount, occurrence_amount])
    bound = _bound(
        canonical_table=canonical, occurrence_table=occurrence, select_star=True,
        measure=SimpleNamespace(name="amount", source_column_id=canonical_amount.id),
    )

    sql = await source_sql.rewrite_for_source(
        bound, object(), target_dialect="postgres",
    )

    assert 'FROM "public"."sales" AS "sales_shipments"' in sql
    assert [(item.name, item.table) for item in parse_one(sql).expressions] == [
        ("amount", "sales_shipments"),
    ]
    assert 'FROM "public"."sales" AS "sales"' not in sql
    assert bound.source_evidence.join_ids == []


@pytest.mark.asyncio
async def test_no_column_count_uses_selected_alias_occurrence(monkeypatch):
    canonical = _table(alias="sales")
    occurrence = _table(alias="sales_shipments", alias_of_table_id=canonical.id)
    occurrence.source_id = canonical.source_id
    canonical_amount = _column(canonical, "amount")
    occurrence_amount = _column(occurrence, "amount")
    _graph(monkeypatch, canonical, occurrence, [canonical_amount, occurrence_amount])
    bound = _bound(
        canonical_table=canonical, occurrence_table=occurrence,
        count_star=True,
    )

    sql = await source_sql._build_no_columns_sql(
        bound, object(), "postgres",
    )

    assert sql == (
        'SELECT COUNT(*) AS "count" FROM '
        '"public"."sales" AS "sales_shipments"'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('sort_field', ['amount', 'unmapped'])
async def test_bound_star_expression_sort_is_preserved_or_fails_clearly(monkeypatch, sort_field):
    """Bug-13080: rendering never makes a permission decision or drops top-N."""
    table = _table(alias='sales')
    column = _column(table, 'amount')
    _graph(monkeypatch, table, table, [column])
    bound = _bound(
        canonical_table=table, occurrence_table=table,
        measure=SimpleNamespace(name='amount', source_column_id=column.id),
        select_star=True, persona_narrowed_star=True,
    )
    bound.logical_query.raw_query = f'SELECT * FROM sales ORDER BY ABS({sort_field}) DESC LIMIT 2 OFFSET 1'
    bound.logical_query.has_unresolvable_order = True
    bound.logical_query.limit = 2
    bound.logical_query.offset = 1
    if sort_field == 'unmapped':
        with pytest.raises(SemanticBindingError, match='Cannot render bound SELECT'):
            await source_sql._build_persona_star_sql(bound, object())
        return
    sql = await source_sql._build_persona_star_sql(bound, object())
    tree = parse_one(sql)
    assert tree.args['limit'].expression.this == '2'
    assert tree.args['offset'].expression.this == '1'
    order = tree.args['order'].expressions[0]
    assert order.args['desc'] is True
    assert isinstance(order.this, exp.Abs)
    assert order.this.this.name == 'amount'
    assert order.this.this.table == 'sales'
