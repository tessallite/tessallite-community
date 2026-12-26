"""Raw-route binding for selected dimension aliases."""
from __future__ import annotations

import importlib
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.ir.logical_query import BoundQuery, LogicalFilter, LogicalQuery
from src.rewrite.raw_sql import RawRouteUnsupported

raw_sql = importlib.import_module("src.rewrite.raw_sql")
pytestmark = pytest.mark.unit
MODEL_ID = uuid4()


def _table(*, alias: str, alias_of_table_id=None, table_type: str = "fact"):
    return SimpleNamespace(
        id=uuid4(), model_id=MODEL_ID, source_id=uuid4(), name="sales",
        physical_name="public.sales", table_type=table_type,
        alias_of_table_id=alias_of_table_id, alias=alias,
    )


def _column(table, name: str, data_type: str = "NUMERIC"):
    return SimpleNamespace(
        id=uuid4(), model_table_id=table.id, column_name=name,
        data_type=data_type,
    )


def _measure(
    name: str, *, source_column_id=None, uda_id=None,
    measure_type: str = "standard", expression: str | None = None,
):
    return SimpleNamespace(
        id=uuid4(), model_id=MODEL_ID, name=name,
        source_column_id=source_column_id, user_defined_attribute_id=uda_id,
        measure_type=measure_type, expression=expression,
        variant_of_measure_id=None, default_agg="sum", is_additive=True,
        data_type="NUMERIC",
    )


def _dimension(name: str, *, source_column_id=None):
    return SimpleNamespace(
        id=uuid4(), model_id=MODEL_ID, name=name,
        source_column_id=source_column_id, user_defined_attribute_id=None,
        calc_expression=None, calc_expression_tables=None,
    )


def _bound(
    group_id, selected_table_ids, *, measures=(), dimensions=(),
    filters=(), order_by=(),
):
    logical_query = LogicalQuery(
        model_id=MODEL_ID, protocol="jdbc",
        raw_query="SELECT semantic_fields FROM sales",
        requested_measures=[measure.name for measure in measures],
        requested_dimensions=[dimension.name for dimension in dimensions],
        filters=list(filters), grain=[], order_by=list(order_by), limit=None,
        offset=None, query_fingerprint="phase3-alias-raw", from_tables=[],
        composed_fact_group_id=group_id,
    )
    bound = BoundQuery(
        logical_query=logical_query,
        model=SimpleNamespace(id=MODEL_ID, deployed_version_id=None),
        resolved_measures=list(measures), resolved_dimensions=list(dimensions),
        resolved_filters=list(filters),
        resolved_dimensions_by_name={
            dimension.name: dimension for dimension in dimensions
        },
    )
    bound.deployed_shape = SimpleNamespace(fact_groups=[{
        "id": group_id,
        "table_bindings": [
            {"model_table_id": table_id} for table_id in selected_table_ids
        ],
    }])
    return bound


def _patch_graph(monkeypatch, tables, columns, *, joins=(), udas=None):
    fixture_tables = {str(row.id): row for row in tables}
    fixture_columns = list(columns)
    for column in fixture_columns:
        parent = getattr(fixture_tables[str(column.model_table_id)], "alias_of_table_id", None)
        if parent is not None and not hasattr(column, "alias_of_column_id"):
            source = next(c for c in fixture_columns if str(c.model_table_id) == str(parent) and c.column_name == column.column_name)
            column.alias_of_column_id = source.id

    tables_by_id = {table.id: table for table in tables}
    columns_by_id = {column.id: column for column in columns}
    uda_by_id = {uda.id: uda for uda in (udas or [])}

    async def _load(_bound_query, _db, _uda_ids):
        return dict(tables_by_id), list(joins), dict(columns_by_id), dict(uda_by_id)

    monkeypatch.setattr(raw_sql, "_load_model_graph", _load)


def _fact_alias_graph():
    canonical = _table(alias="sales")
    occurrence = _table(alias="sales_shipments", alias_of_table_id=canonical.id)
    occurrence.source_id = canonical.source_id
    canonical_amount = _column(canonical, "amount")
    occurrence_amount = _column(occurrence, "amount", "DECIMAL")
    canonical_status = _column(canonical, "status", "TEXT")
    occurrence_status = _column(occurrence, "status", "VARCHAR")
    return SimpleNamespace(
        tables=[canonical, occurrence],
        columns=[canonical_amount, occurrence_amount,
                 canonical_status, occurrence_status],
        canonical=canonical, occurrence=occurrence,
        canonical_amount=canonical_amount, occurrence_amount=occurrence_amount,
        canonical_status=canonical_status, occurrence_status=occurrence_status,
    )


def _joined_alias_graph():
    canonical_fact = _table(alias="sales")
    occurrence_fact = _table(
        alias="sales_shipments", alias_of_table_id=canonical_fact.id,
    )
    occurrence_fact.source_id = canonical_fact.source_id
    canonical_dim = _table(alias="status", table_type="dimension")
    occurrence_dim = _table(
        alias="forecast_status", alias_of_table_id=canonical_dim.id,
        table_type="dimension",
    )
    occurrence_dim.source_id = canonical_dim.source_id
    canonical_fact_key = _column(canonical_fact, "status_id", "INTEGER")
    occurrence_fact_key = _column(occurrence_fact, "status_id", "INT4")
    canonical_amount = _column(canonical_fact, "amount")
    occurrence_amount = _column(occurrence_fact, "amount", "DECIMAL")
    canonical_dim_key = _column(canonical_dim, "id", "INTEGER")
    occurrence_dim_key = _column(occurrence_dim, "id", "INT4")
    join = SimpleNamespace(
        id=uuid4(), left_table_id=occurrence_fact.id,
        right_table_id=occurrence_dim.id,
        left_column_id=occurrence_fact_key.id,
        right_column_id=occurrence_dim_key.id,
        join_type="left", population_participation="undeclared",
    )
    return SimpleNamespace(
        tables=[canonical_fact, occurrence_fact, canonical_dim, occurrence_dim],
        columns=[
            canonical_fact_key, occurrence_fact_key, canonical_amount,
            occurrence_amount, canonical_dim_key, occurrence_dim_key,
        ],
        canonical_fact=canonical_fact, occurrence_fact=occurrence_fact,
        canonical_dim=canonical_dim, occurrence_dim=occurrence_dim,
        canonical_amount=canonical_amount, occurrence_amount=occurrence_amount,
        canonical_dim_key=canonical_dim_key,
        occurrence_dim_key=occurrence_dim_key, join=join,
    )


@pytest.mark.asyncio
async def test_raw_measure_uses_its_own_selected_fact_alias(monkeypatch):
    graph = _fact_alias_graph()
    _patch_graph(monkeypatch, graph.tables, graph.columns)
    measure = _measure("amount", source_column_id=graph.occurrence_amount.id)
    bound = _bound(uuid4(), [graph.occurrence.id], measures=[measure])

    sql = await raw_sql.rewrite_for_raw(bound, None, target_dialect="postgres")

    assert sql == (
        'SELECT "sales_shipments"."amount" AS "amount" '
        'FROM "public"."sales" AS "sales_shipments"'
    )
    assert '"sales"."amount"' not in sql


@pytest.mark.asyncio
async def test_raw_inherited_uda_owner_uses_selected_alias(monkeypatch):
    graph = _fact_alias_graph()
    uda_id = uuid4()
    uda = SimpleNamespace(
        id=uda_id, model_id=MODEL_ID, name="scaled_amount",
        table_id=graph.occurrence.id, expression="amount * 2",
        output_data_type="NUMERIC", validated=True, validation_error=None,
    )
    _patch_graph(monkeypatch, graph.tables, graph.columns, udas=[uda])
    measure = _measure("scaled_amount", uda_id=uda_id)
    bound = _bound(uuid4(), [graph.occurrence.id], measures=[measure])

    sql = await raw_sql.rewrite_for_raw(bound, None, target_dialect="postgres")

    assert '"sales_shipments"."amount" * 2' in sql
    assert '"sales"."amount"' not in sql


@pytest.mark.asyncio
async def test_raw_calc_selected_alone_loads_inherited_alias_dependency(monkeypatch):
    graph = _fact_alias_graph()
    _patch_graph(monkeypatch, graph.tables, graph.columns)
    base = _measure("base_amount", source_column_id=graph.occurrence_amount.id)
    calculated = _measure(
        "total_amount", measure_type="calculated",
        expression='measure("base_amount") * 2',
    )
    bound = _bound(uuid4(), [graph.occurrence.id], measures=[calculated])
    snapshot_resolver = importlib.import_module("src.semantic.snapshot_resolver")

    async def _resolve(_model, _db, _names, *, deployed_shape=None):
        return {base.name: base}

    monkeypatch.setattr(
        snapshot_resolver, "resolve_calc_dependency_measures", _resolve,
    )
    sql = await raw_sql.rewrite_for_raw(bound, object(), target_dialect="postgres")

    assert '"sales_shipments"."amount" * 2' in sql
    assert '"sales"."amount"' not in sql


@pytest.mark.asyncio
async def test_raw_filter_and_order_use_selected_alias_physical_column(monkeypatch):
    graph = _fact_alias_graph()
    _patch_graph(monkeypatch, graph.tables, graph.columns)
    measure = _measure("amount", source_column_id=graph.occurrence_amount.id)
    dimension = _dimension("status", source_column_id=graph.canonical_status.id)
    bound = _bound(
        uuid4(), [graph.occurrence.id], measures=[measure],
        dimensions=[dimension], filters=[LogicalFilter("status", "eq", "open")],
        order_by=[("amount", "DESC")],
    )

    sql = await raw_sql.rewrite_for_raw(bound, None, target_dialect="postgres")

    assert '"sales_shipments"."status" = \'open\'' in sql
    assert 'ORDER BY "sales_shipments"."amount" DESC' in sql
    assert '"sales"."status"' not in sql


@pytest.mark.asyncio
async def test_raw_order_only_dimension_joins_selected_alias(monkeypatch):
    graph = _joined_alias_graph()
    _patch_graph(monkeypatch, graph.tables, graph.columns, joins=[graph.join])
    measure = _measure("amount", source_column_id=graph.occurrence_amount.id)
    order_dimension = _dimension(
        "status_id", source_column_id=graph.canonical_dim_key.id,
    )
    bound = _bound(
        uuid4(), [graph.occurrence_fact.id, graph.occurrence_dim.id],
        measures=[measure], order_by=[("status_id", "ASC")],
    )
    bound.resolved_dimensions_by_name[order_dimension.name] = order_dimension

    sql = await raw_sql.rewrite_for_raw(bound, None, target_dialect="postgres")

    assert 'AS "sales"' not in sql
    assert '"sales_shipments"."status_id" = "forecast_status"."id"' in sql
    assert 'ORDER BY "forecast_status"."id" ASC' in sql


@pytest.mark.asyncio
async def test_raw_refuses_ambiguous_inherited_leaf_with_two_aliases(monkeypatch):
    canonical = _table(alias="sales")
    first = _table(alias="sales_shipments", alias_of_table_id=canonical.id)
    second = _table(alias="sales_forecast", alias_of_table_id=canonical.id)
    first.source_id = canonical.source_id
    second.source_id = canonical.source_id
    canonical_amount = _column(canonical, "amount")
    first_amount = _column(first, "amount", "DECIMAL")
    second_amount = _column(second, "amount", "DECIMAL")
    canonical_status = _column(canonical, "status", "TEXT")
    first_status = _column(first, "status", "VARCHAR")
    second_status = _column(second, "status", "VARCHAR")
    _patch_graph(
        monkeypatch, [canonical, first, second],
        [canonical_amount, first_amount, second_amount,
         canonical_status, first_status, second_status],
    )
    measure = _measure("amount", source_column_id=first_amount.id)
    dimension = _dimension("status", source_column_id=canonical_status.id)
    bound = _bound(
        uuid4(), [first.id, second.id], measures=[measure],
        dimensions=[dimension],
    )

    with pytest.raises(RawRouteUnsupported, match="inside the selected fact group"):
        await raw_sql.rewrite_for_raw(bound, None, target_dialect="postgres")


def test_source_aggregate_renderer_normalizes_legacy_default_aliases_int003():
    """Persisted average/median defaults render as their canonical SQL forms."""
    from src.rewrite.source_sql import _wrap_agg

    expression = '"sales"."amount"'
    assert _wrap_agg("average", expression) == _wrap_agg("avg", expression)
    assert _wrap_agg("average", expression) == f"AVG({expression})"
    assert _wrap_agg("median", expression) == _wrap_agg("p50", expression)
    assert _wrap_agg("median", expression) == (
        f"PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {expression})"
    )
