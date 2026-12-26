"""Main source-path binding for selected table occurrences."""
from __future__ import annotations

import importlib
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlglot
from sqlglot import exp

from src.ir.logical_query import BoundQuery, LogicalQuery, SelectExpression
from src.ir.logical_query import SemanticBindingError


source_sql = importlib.import_module("src.rewrite.source_sql")

pytestmark = pytest.mark.unit

MODEL_ID = uuid4()
SOURCE_ID = uuid4()


@pytest.mark.asyncio
@pytest.mark.parametrize("projection,columns,values", [
    ('ROUND(SUM(amount), 2) AS "Total Sales"', ["Total Sales"], [69.12]),
    # F3: PostgreSQL retains SUM's column label through the cast.
    ('CAST(SUM(amount) AS INT)', ["sum"], [69]),
    ('CAST(SUM(amount) AS INT) AS value', ["value"], [69]),
    ('ROUND(SUM(amount), 2) "Total Sales"', ["Total Sales"], [69.12]),
    ('ROUND(SUM(amount), 2) AS "Total ""Sales"""', ['Total "Sales"'], [69.12]),
    ('ROUND(SUM(amount), 2) AS "Total Sales", CAST(SUM(amount) AS INT) AS "Whole Sales"', ["Total Sales", "Whole Sales"], [69.12, 69]),
])
async def test_wrapped_native_outputs_preserve_bodies_and_occurrence_aliases(monkeypatch, projection, columns, values):
    """Bug-10828: output aliases cannot consume CAST syntax or repeat AS."""
    import sqlite3
    from src.parsing.sql_parser import parse_sql_to_ir
    graph = _graph_for_fact_alias()
    graph.canonical.physical_name = graph.occurrence.physical_name = "sales"
    _patch_graph(monkeypatch, graph)
    measure = _measure("amount", source_column_id=graph.occurrence_amount.id)
    bound = _bound(uuid4(), [graph.occurrence.id], measures=[measure])
    bound.logical_query = parse_sql_to_ir("SELECT " + projection + " FROM sales", str(MODEL_ID))
    bound.logical_query.composed_fact_group_id = bound.deployed_shape.fact_groups[0]["id"]
    sql = await source_sql._build_source_sql(bound, None, target_dialect="postgres")
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE sales(amount REAL)")
        db.executemany("INSERT INTO sales VALUES (?)", [(12.34,), (56.78,)])
        result = db.execute(sql)
        returned_columns = [column[0] for column in result.description]
        assert returned_columns == columns
        assert result.fetchall() == [tuple(values)]


def _table(
    *,
    table_type: str = "fact",
    alias_of_table_id=None,
    alias: str,
):
    return SimpleNamespace(
        id=uuid4(),
        model_id=MODEL_ID,
        source_id=SOURCE_ID,
        physical_name="public.sales",
        table_type=table_type,
        alias_of_table_id=alias_of_table_id,
        alias=alias,
    )


def _column(table, name: str, data_type: str = "NUMERIC"):
    return SimpleNamespace(
        id=uuid4(),
        model_table_id=table.id,
        column_name=name,
        data_type=data_type,
    )


def _measure(name: str, *, source_column_id=None, uda_id=None):
    return SimpleNamespace(
        id=uuid4(),
        model_id=MODEL_ID,
        name=name,
        default_agg="sum",
        is_additive=True,
        measure_type="standard",
        source_column_id=source_column_id,
        user_defined_attribute_id=uda_id,
        expression=None,
        calc_agg_mode=None,
        variant_kind=None,
        variant_of_measure_id=None,
        variant_n=None,
        semi_additive_behavior=None,
        date_dimension_column_id=None,
        date_dimension_uda_id=None,
    )


def _dimension(
    name: str,
    *,
    source_column_id=None,
    calc_expression=None,
    calc_expression_tables=None,
):
    return SimpleNamespace(
        id=uuid4(),
        model_id=MODEL_ID,
        name=name,
        source_column_id=source_column_id,
        user_defined_attribute_id=None,
        calc_expression=calc_expression,
        calc_expression_tables=calc_expression_tables,
        is_time_dim=False,
        time_grain=None,
    )


def _select(raw_text, *, classification, inner_column, alias=None, agg=None):
    return SelectExpression(
        raw_text=raw_text,
        alias=alias,
        classification=classification,
        agg_function=agg,
        inner_column=inner_column,
        inner_literal=None,
    )


def _bound(
    group_id,
    selected_table_ids,
    *,
    measures=(),
    dimensions=(),
    select_expressions=(),
    grain=(),
):
    logical_query = LogicalQuery(
        model_id=MODEL_ID,
        protocol="jdbc",
        raw_query="SELECT semantic_fields FROM sales",
        requested_measures=[measure.name for measure in measures],
        requested_dimensions=[dimension.name for dimension in dimensions],
        filters=[],
        grain=list(grain),
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="phase3-alias-source",
        select_expressions=list(select_expressions),
        from_tables=[],
        composed_fact_group_id=group_id,
    )
    bound = BoundQuery(
        logical_query=logical_query,
        model=SimpleNamespace(id=MODEL_ID, deployed_version_id=None),
        resolved_measures=list(measures),
        resolved_dimensions=list(dimensions),
        resolved_filters=[],
        resolved_dimensions_by_name={
            dimension.name: dimension for dimension in dimensions
        },
    )
    bound.deployed_shape = SimpleNamespace(
        fact_groups=[
            {
                "id": group_id,
                "table_bindings": [
                    {"model_table_id": table_id}
                    for table_id in selected_table_ids
                ],
            }
        ]
    )
    return bound


def _graph_for_fact_alias():
    canonical = _table(alias="sales")
    occurrence = _table(
        alias_of_table_id=canonical.id,
        alias="sales_shipments",
    )
    canonical_amount = _column(canonical, "amount")
    occurrence_amount = _column(occurrence, "amount", "DECIMAL")
    return SimpleNamespace(
        tables={canonical.id: canonical, occurrence.id: occurrence},
        columns={
            canonical_amount.id: canonical_amount,
            occurrence_amount.id: occurrence_amount,
        },
        joins=[],
        canonical=canonical,
        occurrence=occurrence,
        canonical_amount=canonical_amount,
        occurrence_amount=occurrence_amount,
    )


def _graph_for_qualified_dimension_alias():
    canonical_fact = _table(alias="sales")
    occurrence_fact = _table(
        alias_of_table_id=canonical_fact.id,
        alias="sales_shipments",
    )
    canonical_dim = _table(table_type="dimension", alias="status")
    occurrence_dim = _table(
        table_type="dimension",
        alias_of_table_id=canonical_dim.id,
        alias="forecast_status",
    )
    canonical_fact_key = _column(canonical_fact, "status_id", "INTEGER")
    occurrence_fact_key = _column(occurrence_fact, "status_id", "INT4")
    canonical_amount = _column(canonical_fact, "amount")
    occurrence_amount = _column(occurrence_fact, "amount", "DECIMAL")
    canonical_dim_key = _column(canonical_dim, "id", "INTEGER")
    canonical_dim_label = _column(canonical_dim, "label", "TEXT")
    occurrence_dim_key = _column(occurrence_dim, "id", "INT4")
    occurrence_dim_label = _column(occurrence_dim, "label", "VARCHAR")
    join = SimpleNamespace(
        id=uuid4(),
        left_table_id=occurrence_fact.id,
        right_table_id=occurrence_dim.id,
        left_column_id=occurrence_fact_key.id,
        right_column_id=occurrence_dim_key.id,
        join_type="inner",
        population_participation="undeclared",
    )
    return SimpleNamespace(
        tables={
            table.id: table
            for table in (
                canonical_fact,
                occurrence_fact,
                canonical_dim,
                occurrence_dim,
            )
        },
        columns={
            column.id: column
            for column in (
                canonical_fact_key,
                occurrence_fact_key,
                canonical_amount,
                occurrence_amount,
                canonical_dim_key,
                canonical_dim_label,
                occurrence_dim_key,
                occurrence_dim_label,
            )
        },
        joins=[join],
        canonical_fact=canonical_fact,
        occurrence_fact=occurrence_fact,
        canonical_dim=canonical_dim,
        occurrence_dim=occurrence_dim,
        canonical_amount=canonical_amount,
        occurrence_amount=occurrence_amount,
        occurrence_dim_key=occurrence_dim_key,
    )


def _graph_for_ambiguous_dimension_aliases():
    graph = _graph_for_qualified_dimension_alias()
    second_occurrence_dim = _table(
        table_type="dimension",
        alias_of_table_id=graph.canonical_dim.id,
        alias="forecast_status_2",
    )
    second_key = _column(second_occurrence_dim, "id", "INT4")
    second_label = _column(second_occurrence_dim, "label", "VARCHAR")
    graph.tables[second_occurrence_dim.id] = second_occurrence_dim
    graph.columns[second_key.id] = second_key
    graph.columns[second_label.id] = second_label
    graph.second_occurrence_dim = second_occurrence_dim
    return graph


def _settled(cursor):
    from period_test_hierarchy import settled

    return settled(cursor)


def _declare_calendar(monkeypatch, graph, bound, date, **options):
    """State the date hierarchy the model has (Bug-11016): a time comparison's
    periods are levels of a hierarchy built on the measure's date."""
    from period_test_hierarchy import calendar_hierarchy

    rows, dimensions, udas = calendar_hierarchy(
        date.id, date.model_table_id, date.column_name, model_id=MODEL_ID, **options,
    )
    _patch_graph(monkeypatch, graph, udas=udas)
    bound.deployed_shape.hierarchy_rows = rows
    bound.deployed_shape.dimensions = dimensions


def _patch_graph(monkeypatch, graph, *, udas=None):
    fixture_tables = {str(row.id): row for row in graph.tables.values()}
    fixture_columns = list(graph.columns.values())
    for column in fixture_columns:
        parent = getattr(fixture_tables[str(column.model_table_id)], "alias_of_table_id", None)
        if parent is not None and not hasattr(column, "alias_of_column_id"):
            source = next(c for c in fixture_columns if str(c.model_table_id) == str(parent) and c.column_name == column.column_name)
            column.alias_of_column_id = source.id

    async def _load(_bound_query, _db, _uda_ids):
        return (
            dict(graph.tables),
            list(graph.joins),
            dict(graph.columns),
            dict(udas or {}),
        )

    monkeypatch.setattr(source_sql, "_load_model_graph", _load)


@pytest.mark.asyncio
async def test_main_source_binds_each_measure_to_its_own_fact_occurrence(
    monkeypatch,
):
    graph = _graph_for_fact_alias()
    _patch_graph(monkeypatch, graph)
    measure = _measure("amount", source_column_id=graph.occurrence_amount.id)
    bound = _bound(
        uuid4(),
        [graph.occurrence.id],
        measures=[measure],
        select_expressions=[
            _select(
                "SUM(amount) AS total",
                classification="analytical",
                inner_column="amount",
                alias="total",
                agg="sum",
            )
        ],
    )

    sql = await source_sql._build_source_sql(
        bound, None, target_dialect="postgres",
    )

    assert sql == (
        'SELECT SUM("sales_shipments"."amount") AS "total" '
        'FROM "public"."sales" AS "sales_shipments"'
    )
    assert '"sales"."amount"' not in sql

    canonical_bound = _bound(
        uuid4(), [graph.canonical.id], measures=[_measure("amount", source_column_id=graph.canonical_amount.id)],
        select_expressions=list(bound.logical_query.select_expressions),
    )
    canonical_sql = await source_sql._build_source_sql(
        canonical_bound, None, target_dialect="postgres",
    )
    assert canonical_sql == (
        'SELECT SUM("sales"."amount") AS "total" '
        'FROM "public"."sales" AS "sales"'
    )
    assert measure.source_column_id == graph.occurrence_amount.id
    assert graph.canonical_amount.model_table_id == graph.canonical.id


@pytest.mark.parametrize("as_dimension", [False, True])
@pytest.mark.asyncio
async def test_main_source_resolves_inherited_uda_owner_to_selected_alias(
    monkeypatch, as_dimension,
):
    graph = _graph_for_fact_alias()
    uda_id = uuid4()
    uda = SimpleNamespace(
        id=uda_id,
        model_id=MODEL_ID,
        name="scaled_amount_attr",
        table_id=graph.canonical.id if as_dimension else graph.occurrence.id,
        expression="amount * 2",
        output_data_type="NUMERIC",
        validated=True,
        validation_error=None,
    )
    _patch_graph(monkeypatch, graph, udas={uda_id: uda})
    measure = _measure("scaled_amount", uda_id=uda_id)
    bound = _bound(
        uuid4(),
        [graph.occurrence.id],
        measures=[measure],
        select_expressions=[
            _select(
                "SUM(scaled_amount) AS total",
                classification="analytical",
                inner_column="scaled_amount",
                alias="total",
                agg="sum",
            )
        ],
    )
    if as_dimension:
        dimension = _dimension("scaled_amount")
        dimension.user_defined_attribute_id = uda_id
        bound = _bound(
            uuid4(), [graph.occurrence.id], dimensions=[dimension],
            grain=[dimension.name], select_expressions=[
                _select(dimension.name, classification="passthrough", inner_column=dimension.name),
            ],
        )

    sql = await source_sql._build_source_sql(
        bound, None, target_dialect="postgres",
    )

    assert '"sales_shipments"."amount"' in sql
    assert '"sales"."amount"' not in sql
    if as_dimension:
        assert 'GROUP BY ("sales_shipments"."amount" * 2)' in sql
    else:
        assert 'SUM(("sales_shipments"."amount" * 2))' in sql
    assert uda.table_id == (graph.canonical.id if as_dimension else graph.occurrence.id)


@pytest.mark.asyncio
async def test_main_source_uses_alias_for_calc_dimension_table_only_lineage(
    monkeypatch,
):
    graph = _graph_for_fact_alias()
    _patch_graph(monkeypatch, graph)
    dimension = _dimension(
        "double_amount",
        calc_expression="amount * 2",
        calc_expression_tables=[graph.canonical.id],
    )
    bound = _bound(
        uuid4(),
        [graph.occurrence.id],
        dimensions=[dimension],
        select_expressions=[
            _select(
                "double_amount",
                classification="passthrough",
                inner_column="double_amount",
            )
        ],
        grain=["double_amount"],
    )

    sql = await source_sql._build_source_sql(
        bound, None, target_dialect="postgres",
    )

    assert sql == (
        'SELECT ("sales_shipments"."amount" * 2) AS "double_amount" '
        'FROM "public"."sales" AS "sales_shipments" '
        'GROUP BY ("sales_shipments"."amount" * 2)'
    )


@pytest.mark.asyncio
async def test_main_source_preserves_direct_qualified_alias_join(
    monkeypatch,
):
    graph = _graph_for_qualified_dimension_alias()
    _patch_graph(monkeypatch, graph)
    measure = _measure("amount", source_column_id=graph.occurrence_amount.id)
    dimension = _dimension(
        "status",
        source_column_id=graph.occurrence_dim_key.id,
    )
    bound = _bound(
        uuid4(),
        [graph.occurrence_fact.id, graph.occurrence_dim.id],
        measures=[measure],
        dimensions=[dimension],
        select_expressions=[
            _select(
                "status",
                classification="passthrough",
                inner_column="status",
            ),
            _select(
                "SUM(amount) AS total",
                classification="analytical",
                inner_column="amount",
                alias="total",
                agg="sum",
            ),
        ],
        grain=["status"],
    )

    sql = await source_sql._build_source_sql(
        bound, None, target_dialect="postgres",
    )

    assert '"forecast_status"."id" AS "status"' in sql
    assert '"sales_shipments"."amount"' in sql
    assert (
        '"sales_shipments"."status_id" = "forecast_status"."id"'
        in sql
    )
    assert '"public"."sales" AS "sales"' not in sql


@pytest.mark.asyncio
async def test_main_source_refuses_ambiguous_inherited_dimension(
    monkeypatch,
):
    graph = _graph_for_ambiguous_dimension_aliases()
    _patch_graph(monkeypatch, graph)
    measure = _measure("amount", source_column_id=graph.occurrence_amount.id)
    dimension = _dimension(
        "status",
        source_column_id=next(
            column.id
            for column in graph.columns.values()
            if column.model_table_id == graph.canonical_dim.id
            and column.column_name == "id"
        ),
    )
    bound = _bound(
        uuid4(),
        [
            graph.occurrence_fact.id,
            graph.occurrence_dim.id,
            graph.second_occurrence_dim.id,
        ],
        measures=[measure],
        dimensions=[dimension],
        select_expressions=[
            _select(
                "status",
                classification="passthrough",
                inner_column="status",
            ),
            _select(
                "SUM(amount) AS total",
                classification="analytical",
                inner_column="amount",
                alias="total",
                agg="sum",
            ),
        ],
        grain=["status"],
    )

    with pytest.raises(SemanticBindingError, match="outside the selected fact group"):
        await source_sql._build_source_sql(
            bound, None, target_dialect="postgres",
        )


@pytest.mark.asyncio
async def test_main_source_qualified_calc_expression_uses_selected_alias(monkeypatch):
    """A calculated dimension may spell its physical leaf with a table
    qualifier. Binding still replaces that canonical owner with the selected
    alias occurrence before emitting SELECT and GROUP BY."""
    graph = _graph_for_fact_alias()
    _patch_graph(monkeypatch, graph)
    dimension = _dimension(
        "double_amount",
        calc_expression='"sales"."amount" * 2',
        calc_expression_tables=[graph.canonical.id],
    )
    bound = _bound(
        uuid4(), [graph.occurrence.id], dimensions=[dimension],
        select_expressions=[
            _select(
                "double_amount", classification="passthrough",
                inner_column="double_amount",
            )
        ],
        grain=["double_amount"],
    )

    sql = await source_sql._build_source_sql(
        bound, None, target_dialect="postgres",
    )

    assert '"sales_shipments"."amount" * 2' in sql
    assert '"sales"."amount"' not in sql


@pytest.mark.asyncio
async def test_main_source_alias_having_and_order_keep_physical_alias(monkeypatch):
    graph = _graph_for_fact_alias()
    _patch_graph(monkeypatch, graph)
    measure = _measure("amount", source_column_id=graph.occurrence_amount.id)
    bound = _bound(
        uuid4(), [graph.occurrence.id], measures=[measure],
        select_expressions=[
            _select(
                "SUM(amount) AS total", classification="analytical",
                inner_column="amount", alias="total", agg="sum",
            )
        ],
    )
    bound.logical_query.having_raw = "HAVING total > 1"
    bound.logical_query.order_by = [("amount", "DESC")]

    sql = await source_sql._build_source_sql(
        bound, None, target_dialect="postgres",
    )

    assert 'HAVING SUM("sales_shipments"."amount") > 1' in sql
    assert 'ORDER BY "total" DESC' in sql
    assert '"sales"."amount"' not in sql


@pytest.mark.asyncio
async def test_main_source_selected_alias_resolves_rls_owner(monkeypatch):
    """The owner token is unique only after the selected occurrence scope is
    applied; the physical source name itself is shared by canonical and alias
    tables."""
    graph = _graph_for_fact_alias()
    _patch_graph(monkeypatch, graph)
    measure = _measure("amount", source_column_id=graph.occurrence_amount.id)
    bound = _bound(
        uuid4(), [graph.occurrence.id], measures=[measure],
        select_expressions=[
            _select(
                "SUM(amount)", classification="analytical",
                inner_column="amount", agg="sum",
            )
        ],
    )

    sql = await source_sql._build_source_sql(
        bound, None, target_dialect="postgres",
        security_column_owners=[("tenant_id", "sales")],
    )

    assert 'FROM "public"."sales" AS "sales_shipments"' in sql
    assert '"sales"."amount"' not in sql


@pytest.mark.asyncio
async def test_unused_calculated_dimension_does_not_divert_no_column_path(monkeypatch):
    graph = _graph_for_fact_alias()
    count_measure = _measure("__row_count")
    bound = _bound(
        uuid4(), [graph.occurrence.id], measures=[count_measure],
    )
    unused = _dimension(
        "unused_calc", calc_expression="amount * 2",
        calc_expression_tables=[graph.canonical.id],
    )
    bound.resolved_dimensions_by_name[unused.name] = unused

    async def _no_columns(*_args, **_kwargs):
        return "NO_COLUMN_SENTINEL"

    monkeypatch.setattr(source_sql, "_build_no_columns_sql", _no_columns)

    sql = await source_sql._build_source_sql(
        bound, None, target_dialect="postgres",
    )

    assert sql == "NO_COLUMN_SENTINEL"


@pytest.mark.parametrize("kind", ["pct_change", "cagr", "lag"])
@pytest.mark.parametrize("linked_anchor", [False, True])
@pytest.mark.asyncio
async def test_variant_base_and_date_anchor_use_selected_alias(monkeypatch, kind, linked_anchor):
    import sqlglot

    graph = _graph_for_fact_alias()
    canonical_date = _column(graph.canonical, "ship_date", "DATE")
    occurrence_date = _column(graph.occurrence, "ship_date", "DATE")
    graph.columns.update({canonical_date.id: canonical_date, occurrence_date.id: occurrence_date})
    selected_ids = [graph.occurrence.id]
    anchor_column = canonical_date
    anchor_alias = graph.occurrence.alias
    if linked_anchor:
        canonical_calendar = _table(table_type="dimension", alias="calendar")
        calendar_alias = _table(table_type="dimension", alias="shipment_calendar", alias_of_table_id=canonical_calendar.id)
        canonical_calendar.physical_name = calendar_alias.physical_name = "public.calendar"
        anchor_column = _column(canonical_calendar, "ship_date", "DATE")
        alias_anchor = _column(calendar_alias, "ship_date", "DATE")
        graph.tables.update({canonical_calendar.id: canonical_calendar, calendar_alias.id: calendar_alias})
        graph.columns.update({anchor_column.id: anchor_column, alias_anchor.id: alias_anchor})
        graph.joins.append(SimpleNamespace(
            id=uuid4(), left_table_id=graph.occurrence.id, right_table_id=calendar_alias.id,
            left_column_id=occurrence_date.id, right_column_id=alias_anchor.id,
            join_type="inner", cardinality="many_to_one", population_participation="undeclared",
        ))
        selected_ids.append(calendar_alias.id)
        anchor_alias = calendar_alias.alias
    _patch_graph(monkeypatch, graph)
    base = _measure("amount", source_column_id=graph.occurrence_amount.id)
    # Every variant carries its base measure's source reference (Bug-10983).
    variant = _measure("amount_change", source_column_id=graph.occurrence_amount.id)
    variant.variant_kind = kind
    variant.variant_of_measure_id = base.id
    variant.variant_n = 1
    # The variant's date is its base measure's default date dimension, and
    # the report's period is that same date.
    base.date_dimension_column_id = anchor_column.id
    variant.date_dimension_column_id = anchor_column.id
    dimension = _dimension("ship_day", source_column_id=anchor_column.id)
    dimension.is_time_dim = True
    dimension.time_grain = "year" if kind == "cagr" else "day"

    async def _base_measures(*_args, **_kwargs):
        return {str(base.id): base}

    monkeypatch.setattr(
        "src.rewrite.snapshot_graph_resolvers.resolve_measures_by_id", _base_measures,
    )
    bound = _bound(
        uuid4(), selected_ids, measures=[variant], dimensions=[dimension],
        grain=[dimension.name], select_expressions=[
            _select(dimension.name, classification="passthrough", inner_column=dimension.name),
            _select("SUM(amount_change)", classification="analytical", inner_column=variant.name, agg="sum"),
        ],
    )
    if kind == "cagr":
        _declare_calendar(monkeypatch, graph, bound, anchor_column, units=("year",))
    sql = await source_sql._build_source_sql(bound, object(), target_dialect="postgres")
    tree = sqlglot.parse_one(sql, read="postgres")
    assert '"sales_shipments"."amount"' in sql
    # Bug-11016: periods are members read from the model's rows, so the date
    # is read where the cells and the member list are built, never inside a
    # window. Every read of it uses the selected alias.
    dates = {column.table for column in tree.find_all(sqlglot.exp.Column)
             if column.name == "ship_date" and not column.find_ancestor(sqlglot.exp.Join)}
    assert dates - {"tess_period_rows"} == {anchor_alias}
    assert base.date_dimension_column_id == anchor_column.id
    assert base.source_column_id == graph.occurrence_amount.id


@pytest.mark.parametrize("expression,expected", [
    ("ABS(SUM(amount_ytd))", [100.25, 150.625]),
    ("ROUND(ABS(SUM(amount_ytd)), 2)", [100.25, 150.63]),
    ("CAST(ABS(SUM(amount_ytd)) AS INTEGER)", [100, 150]),
    ("SUM(amount_ytd)", [-100.25, -150.625]),
    ("amount_ytd", [-100.25, -150.625]),
])
@pytest.mark.parametrize("sort", ["business_date", "result", "amount_ytd", "2"])
@pytest.mark.parametrize("lifted", [False, True])
@pytest.mark.asyncio
async def test_source_completed_variant_preserves_scalar_expression(monkeypatch, expression, expected, sort, lifted):
    import sqlite3
    import sqlglot
    from unittest.mock import AsyncMock, MagicMock
    from src.parsing.sql_parser import parse_sql_to_ir

    graph = _graph_for_fact_alias()
    graph.canonical.physical_name = graph.occurrence.physical_name = "sales"
    date = _column(graph.canonical, "business_date", "DATE")
    occurrence_date = _column(graph.occurrence, "business_date", "DATE")
    graph.columns.update({date.id: date, occurrence_date.id: occurrence_date})
    _patch_graph(monkeypatch, graph)
    base = _measure("amount", source_column_id=graph.occurrence_amount.id)
    variant = _measure("amount_ytd", source_column_id=graph.occurrence_amount.id)
    variant.variant_kind = "ytd"
    variant.variant_of_measure_id = base.id
    base.date_dimension_column_id = variant.date_dimension_column_id = date.id
    dimension = _dimension("business_date", source_column_id=date.id)
    dimension.is_time_dim, dimension.time_grain = True, "day"

    async def _bases(*_args, **_kwargs):
        return {str(base.id): base}
    monkeypatch.setattr("src.rewrite.snapshot_graph_resolvers.resolve_measures_by_id", _bases)
    bound = _bound(uuid4(), [graph.occurrence.id], measures=[variant], dimensions=[dimension])
    bound.logical_query = parse_sql_to_ir(
        f"SELECT business_date, {expression} AS result FROM sales "
        + ("WHERE business_date = '2026-01-02' " if lifted else "")
        + f"GROUP BY business_date ORDER BY {sort} DESC LIMIT 2", str(MODEL_ID),
    )
    bound.logical_query.composed_fact_group_id = bound.deployed_shape.fact_groups[0]["id"]
    _declare_calendar(monkeypatch, graph, bound, date, units=("year",))
    metadata = MagicMock()
    metadata.get = AsyncMock(return_value=None)
    no_calendar = MagicMock()
    no_calendar.first.return_value = None
    metadata.execute = AsyncMock(return_value=no_calendar)
    if lifted:
        bound.resolved_filters = list(bound.logical_query.filters)
    sql = await source_sql._build_source_sql(bound, metadata, target_dialect="postgres")
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE sales (business_date TEXT, amount REAL)")
        db.executemany("INSERT INTO sales VALUES (?, ?)", [
            ("2026-01-01", -100.25), ("2026-01-02", -50.375),
        ])
        # SQLite's generator retains EXTRACT, which SQLite cannot execute.
        # Adapt only the calendar YEAR operator; the owned measure/window and
        # its enclosing scalar expression remain the production compiler AST.
        tree = sqlglot.parse_one(sql, read="postgres")
        for extract in list(tree.find_all(sqlglot.exp.Extract)):
            assert extract.this.name.upper() == "YEAR"
            extract.replace(sqlglot.exp.Cast(
                this=sqlglot.exp.Anonymous(this="STRFTIME", expressions=[
                    sqlglot.exp.Literal.string("%Y"), extract.expression.copy(),
                ]), to=sqlglot.exp.DataType.build("INTEGER"),
            ))
        sqlite_sql = tree.sql(dialect="sqlite")
        try:
            _columns, result = _settled(db.execute(sqlite_sql))
        except sqlite3.OperationalError as exc:
            raise AssertionError(sqlite_sql) from exc
    if lifted:
        expected = expected[-1:]
    elif sort == "business_date":
        expected = list(reversed(expected))
    else:
        expected = sorted(expected, reverse=True)
    assert [row[1] for row in result] == pytest.approx(expected)


@pytest.mark.parametrize("aggregation", ["min", "max", "avg", "count_distinct"])
@pytest.mark.parametrize("kind", ["ytd", "qtd", "mtd", "wtd", "ytd_prior_year"])
@pytest.mark.asyncio
async def test_source_period_to_date_native_algebra(monkeypatch, aggregation, kind):
    import sqlite3
    import sqlglot
    from datetime import date as Date
    from unittest.mock import AsyncMock, MagicMock
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.ir.logical_query import SemanticBindingError
    graph = _graph_for_fact_alias()
    date = _column(graph.canonical, "business_date", "DATE")
    occurrence_date = _column(graph.occurrence, "business_date", "DATE")
    graph.columns.update({date.id: date, occurrence_date.id: occurrence_date})
    _patch_graph(monkeypatch, graph)
    base = _measure("amount", source_column_id=graph.occurrence_amount.id)
    base.default_agg = aggregation
    variant = _measure("amount_ptd", source_column_id=graph.occurrence_amount.id)
    variant.default_agg, variant.variant_kind = aggregation, kind
    variant.variant_of_measure_id = base.id
    base.date_dimension_column_id = variant.date_dimension_column_id = date.id
    dimension = _dimension("business_date", source_column_id=date.id)
    dimension.is_time_dim, dimension.time_grain = True, "day"
    async def _bases(*_args, **_kwargs):
        return {str(base.id): base}
    monkeypatch.setattr("src.rewrite.snapshot_graph_resolvers.resolve_measures_by_id", _bases)
    bound = _bound(uuid4(), [graph.occurrence.id], measures=[variant], dimensions=[dimension])
    bound.logical_query = parse_sql_to_ir(
        "SELECT business_date, amount_ptd FROM sales GROUP BY business_date", str(MODEL_ID))
    bound.logical_query.composed_fact_group_id = bound.deployed_shape.fact_groups[0]["id"]
    # SQLite cannot parse the statement of a counterpart over four levels;
    # the prior-year case states the year level only.
    _declare_calendar(monkeypatch, graph, bound, date,
                      **({"units": ("year",)} if kind == "ytd_prior_year" else {}))
    metadata = MagicMock()
    metadata.get = AsyncMock(return_value=None)
    no_calendar = MagicMock()
    no_calendar.first.return_value = None
    metadata.execute = AsyncMock(return_value=no_calendar)
    tree = sqlglot.parse_one(await source_sql._build_source_sql(bound, metadata, target_dialect="postgres"), read="postgres")
    for node in list(tree.find_all(sqlglot.exp.Extract)):
        node.replace(sqlglot.exp.Anonymous(this="TEST_EXTRACT", expressions=[sqlglot.exp.Literal.string(node.this.name.upper()),node.expression.copy()]))
    def extract(unit,value):
        day = Date.fromisoformat(value)
        return {"YEAR":day.year,"MONTH":day.month,"DAY":day.day,"QUARTER":(day.month-1)//3+1,"WEEK":day.isocalendar().week,"ISOYEAR":day.isocalendar().year,"ISODOW":day.isoweekday(),"DOW":day.isoweekday()%7,"DOY":day.timetuple().tm_yday}[unit]
    with sqlite3.connect(":memory:") as db:
        db.create_function("TEST_EXTRACT",2,extract)
        db.execute("ATTACH DATABASE ':memory:' AS public")
        db.execute("CREATE TABLE public.sales(business_date TEXT,amount REAL)")
        db.executemany("INSERT INTO public.sales VALUES (?,?)",[("2026-10-01",100),("2026-10-02",20),("2026-10-02",0),("2026-10-02",100),("2026-10-02",None)])
        _columns, rows = _settled(db.execute(tree.sql(dialect="sqlite")))
    expected = [None,None] if kind == "ytd_prior_year" else ([1,3] if aggregation=="count_distinct" else [100,{"min":0,"max":100,"avg":55}[aggregation]])
    assert [row[0] for row in rows] == ["2026-10-01","2026-10-02"]
    assert [row[1] for row in rows] == expected


@pytest.mark.parametrize("hierarchy_level", [False, True])
@pytest.mark.asyncio
async def test_canonical_key_and_caption_use_dimension_alias(monkeypatch, hierarchy_level):
    from src.api.routes import _augment_execute_with_caption_columns

    graph = _graph_for_qualified_dimension_alias()
    _patch_graph(monkeypatch, graph)
    canonical_columns = {
        column.column_name: column for column in graph.columns.values()
        if column.model_table_id == graph.canonical_dim.id
    }
    name = "Status.level" if hierarchy_level else "status"
    dimension = _dimension(name, source_column_id=canonical_columns["id"].id)
    dimension.display_column_id = canonical_columns["label"].id
    dimension.is_hierarchy_level = hierarchy_level
    level_id = uuid4()
    if hierarchy_level:
        dimension.hierarchy_level_id = level_id
    measure = _measure("amount", source_column_id=graph.occurrence_amount.id)
    bound = _bound(
        uuid4(), [graph.occurrence_fact.id, graph.occurrence_dim.id],
        measures=[measure], dimensions=[dimension], grain=[name],
        select_expressions=[
            _select(f'"{name}"', classification="passthrough", inner_column=name, alias=name),
            _select("SUM(amount)", classification="analytical", inner_column="amount", agg="sum"),
        ],
    )

    async def _get(_model, column_id):
        return graph.columns.get(column_id)

    async def _scalar(stmt):
        column = graph.columns.get(stmt.compile().params["id_1"])
        return column.id if column is not None else None

    # Bug-10627: the caption is the display attribute of the hierarchy level
    # keyed on the dimension's column (never the flat display_column_id).
    bound.deployed_shape.hierarchy_rows = [{
        "id": str(uuid4()), "name": "Status",
        "levels": [{
            "id": str(level_id), "name": "level", "ordinal": 0,
            "key_attribute_id": str(canonical_columns["id"].id),
            "key_attribute_source": "physical_column",
            "attributes": [{
                "attribute_id": str(canonical_columns["label"].id),
                "attribute_source": "physical_column", "role": "display",
            }],
        }],
    }]
    aliases = await _augment_execute_with_caption_columns(
        bound, SimpleNamespace(get=_get, scalar=_scalar), [name],
    )
    sql = await source_sql._build_source_sql(bound, None, target_dialect="postgres")
    assert aliases == [f"{name}__caption"]
    assert f'"forecast_status"."id" AS "{name}"' in sql
    caption = next(item for item in sqlglot.parse_one(sql, read="postgres").expressions
                   if item.alias == f"{name}__caption")
    assert {(c.table, c.name) for c in caption.find_all(exp.Column)} == {
        ("forecast_status", "label"), ("forecast_status", "id"),
    }
    assert '"sales_shipments"."amount"' in sql
    assert dimension.source_column_id == canonical_columns["id"].id
    assert dimension.display_column_id == canonical_columns["label"].id


# Bug-10795: outer period ordering uses actual output occurrences.
@pytest.mark.parametrize("sort", ["second", "4", "amount"])
@pytest.mark.asyncio
async def test_period_outer_sort_uses_actual_repeated_native_projection_occurrences(monkeypatch, sort):
    import sqlite3
    import sqlglot
    from unittest.mock import AsyncMock, MagicMock
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.ir.logical_query import SemanticBindingError
    graph = _graph_for_fact_alias()
    graph.canonical.physical_name = graph.occurrence.physical_name = "sales"
    date = _column(graph.canonical, "business_date", "DATE")
    occurrence_date = _column(graph.occurrence, "business_date", "DATE")
    graph.columns.update({date.id: date, occurrence_date.id: occurrence_date})
    _patch_graph(monkeypatch, graph)
    base = _measure("amount", source_column_id=graph.occurrence_amount.id)
    variant = _measure("amount_ytd", source_column_id=graph.occurrence_amount.id)
    variant.variant_kind, variant.variant_of_measure_id = "ytd", base.id
    base.date_dimension_column_id = variant.date_dimension_column_id = date.id
    dimension = _dimension("business_date", source_column_id=date.id)
    dimension.is_time_dim, dimension.time_grain = True, "day"
    async def _bases(*_args, **_kwargs):
        return {str(base.id): base}
    monkeypatch.setattr("src.rewrite.snapshot_graph_resolvers.resolve_measures_by_id", _bases)
    bound = _bound(uuid4(), [graph.occurrence.id], measures=[variant,base], dimensions=[dimension])
    bound.logical_query = parse_sql_to_ir(
        "SELECT business_date,amount_ytd AS total, SUM(amount) AS first, SUM(amount) AS second "
        "FROM sales WHERE business_date='2026-01-02' GROUP BY business_date "
        f"ORDER BY {sort} DESC LIMIT 1", str(MODEL_ID))
    bound.logical_query.composed_fact_group_id = bound.deployed_shape.fact_groups[0]["id"]
    _declare_calendar(monkeypatch, graph, bound, date, units=("year",))
    bound.resolved_filters = list(bound.logical_query.filters)
    metadata = MagicMock()
    metadata.get = AsyncMock(return_value=None)
    calendar = MagicMock()
    calendar.first.return_value = None
    metadata.execute = AsyncMock(return_value=calendar)
    if sort == "amount":
        with pytest.raises(SemanticBindingError, match="under several names"):
            await source_sql._build_source_sql(bound,metadata,target_dialect="postgres")
        return
    sql = await source_sql._build_source_sql(bound,metadata,target_dialect="postgres")
    tree = sqlglot.parse_one(sql,read="postgres")
    for extract in tree.find_all(sqlglot.exp.Extract):
        assert extract.this.name.upper() == "YEAR"
        extract.replace(sqlglot.exp.Anonymous(this="STRFTIME",expressions=[
            sqlglot.exp.Literal.string("%Y"),extract.expression.copy()]))
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE sales(business_date TEXT,amount REAL)")
        db.executemany("INSERT INTO sales VALUES (?,?)",[("2026-01-01",100),("2026-01-02",50)])
        columns, rows = _settled(db.execute(tree.sql(dialect="sqlite")))
        assert columns == ["business_date","total","first","second"]
        assert rows == [("2026-01-02",150,50,50)]


@pytest.mark.parametrize("kind", ["ytd", "qtd", "mtd", "wtd"])
@pytest.mark.parametrize("with_ytd", [False, True])
@pytest.mark.asyncio
async def test_filtered_period_values_are_invariant_when_another_figure_is_selected(monkeypatch, kind, with_ytd):
    """Bug-10803 / external R1: adding YTD cannot change another completed figure."""
    import sqlite3
    import sqlglot
    from unittest.mock import AsyncMock, MagicMock
    from src.parsing.sql_parser import parse_sql_to_ir

    graph = _graph_for_fact_alias()
    graph.canonical.physical_name = graph.occurrence.physical_name = "sales"
    date = _column(graph.canonical, "business_date", "DATE")
    occurrence_date = _column(graph.occurrence, "business_date", "DATE")
    graph.columns.update({date.id: date, occurrence_date.id: occurrence_date})
    _patch_graph(monkeypatch, graph)
    base = _measure("amount", source_column_id=graph.occurrence_amount.id)
    variants = []
    for name, variant_kind in [("figure", kind)] + ([("other_ytd", "ytd")] if with_ytd else []):
        variant = _measure(name, source_column_id=graph.occurrence_amount.id)
        variant.variant_kind, variant.variant_of_measure_id = variant_kind, base.id
        base.date_dimension_column_id = variant.date_dimension_column_id = date.id
        variants.append(variant)
    dimension = _dimension("business_date", source_column_id=date.id)
    dimension.is_time_dim, dimension.time_grain = True, "day"
    async def _bases(*_args, **_kwargs):
        return {str(base.id): base}
    monkeypatch.setattr("src.rewrite.snapshot_graph_resolvers.resolve_measures_by_id", _bases)
    bound = _bound(uuid4(), [graph.occurrence.id], measures=variants, dimensions=[dimension])
    projection = ", ".join(f"SUM({variant.name}) AS {variant.name}" for variant in variants)
    bound.logical_query = parse_sql_to_ir(
        f"SELECT business_date, {projection} FROM sales WHERE business_date = '2026-10-04' GROUP BY business_date", str(MODEL_ID))
    bound.logical_query.composed_fact_group_id = bound.deployed_shape.fact_groups[0]["id"]
    _declare_calendar(monkeypatch, graph, bound, date)
    bound.resolved_filters = list(bound.logical_query.filters)
    metadata = MagicMock()
    metadata.get = AsyncMock(return_value=None)
    no_calendar = MagicMock()
    no_calendar.first.return_value = None
    metadata.execute = AsyncMock(return_value=no_calendar)
    sql = await source_sql._build_source_sql(bound, metadata, target_dialect="postgres")
    tree = sqlglot.parse_one(sql, read="postgres")
    for extract in list(tree.find_all(sqlglot.exp.Extract)):
        unit = extract.this.name.upper()
        if unit == "QUARTER":
            replacement = sqlglot.parse_one("CAST((CAST(STRFTIME('%m', d) AS INTEGER) + 2) / 3 AS INTEGER)")
            for column in list(replacement.find_all(sqlglot.exp.Column)):
                column.replace(extract.expression.copy())
        else:
            fmt = {"YEAR": "%Y", "MONTH": "%m", "WEEK": "%W", "ISOYEAR": "%Y"}[unit]
            replacement = sqlglot.exp.Cast(this=sqlglot.exp.Anonymous(this="STRFTIME", expressions=[sqlglot.exp.Literal.string(fmt), extract.expression.copy()]), to=sqlglot.exp.DataType.build("INTEGER"))
        extract.replace(replacement)
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE sales (business_date TEXT, amount REAL)")
        db.executemany("INSERT INTO sales VALUES (?, ?)", [("2026-10-01", 10), ("2026-10-04", 5)])
        columns, rows = _settled(db.execute(tree.sql(dialect="sqlite")))
        assert columns == ["business_date"] + [variant.name for variant in variants]
        assert rows == [("2026-10-04", *([15] * len(variants)))]


@pytest.mark.parametrize("component", ["variant", "calculated"])
@pytest.mark.parametrize("formula", ["SUM(special) / NULLIF(SUM(amount), 0)", "COALESCE(SUM(special) / NULLIF(SUM(amount), 0), 0)", "CASE WHEN SUM(amount) > 0 THEN SUM(special) ELSE 0 END"])
@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.asyncio
async def test_composable_semantic_measure_preserves_completed_values(monkeypatch, component, formula, standalone):
    """Bug-10804: full formula values are independent of standalone output."""
    import sqlite3
    import sqlglot
    from unittest.mock import AsyncMock, MagicMock
    from src.parsing.sql_parser import parse_sql_to_ir
    graph = _graph_for_fact_alias()
    date = _column(graph.canonical, "business_date", "DATE")
    occurrence_date = _column(graph.occurrence, "business_date", "DATE")
    graph.columns.update({date.id: date, occurrence_date.id: occurrence_date})
    dimension = _dimension("business_date", source_column_id=date.id)
    dimension.is_time_dim, dimension.time_grain = True, "day"
    _patch_graph(monkeypatch, graph)
    amount = _measure("amount", source_column_id=graph.occurrence_amount.id)
    special = _measure("special", source_column_id=graph.occurrence_amount.id)
    if component == "variant":
        special.variant_kind, special.variant_of_measure_id = "ytd", amount.id
        amount.date_dimension_column_id = special.date_dimension_column_id = date.id
    elif component == "calculated":
        special.measure_type, special.expression, special.calc_agg_mode = "calculated", 'measure("amount")', "expression_as_written"
    else:
        special.semi_additive_behavior = "last_non_empty"
    async def _bases(*_args, **_kwargs):
        return {str(amount.id): amount}
    monkeypatch.setattr("src.rewrite.snapshot_graph_resolvers.resolve_measures_by_id", _bases)
    monkeypatch.setattr("src.rewrite.snapshot_graph_resolvers.resolve_time_dimensions", AsyncMock(return_value=[]))
    bound = _bound(uuid4(), [graph.occurrence.id], measures=[amount, special], dimensions=[dimension], grain=[dimension.name])
    bound.logical_query = parse_sql_to_ir(f"SELECT business_date, {formula} AS ratio" + (", SUM(special) AS own" if standalone else "") + " FROM sales GROUP BY business_date", str(MODEL_ID))
    bound.logical_query.composed_fact_group_id = bound.deployed_shape.fact_groups[0]["id"]
    if component == "variant":
        _declare_calendar(monkeypatch, graph, bound, date, units=("year",))
    assert bound.logical_query.select_expressions[1].composable
    metadata = MagicMock()
    metadata.get = AsyncMock(return_value=None)
    no_calendar = MagicMock()
    no_calendar.first.return_value = None
    metadata.execute = AsyncMock(return_value=no_calendar)
    rendered = await source_sql._build_source_sql(bound, metadata, target_dialect="postgres")
    tree = sqlglot.parse_one(rendered, read="postgres")
    for extract in list(tree.find_all(sqlglot.exp.Extract)):
        assert extract.this.name.upper() == "YEAR"
        replacement = sqlglot.exp.Cast(this=sqlglot.exp.Anonymous(this="STRFTIME", expressions=[sqlglot.exp.Literal.string("%Y"), extract.expression.copy()]), to=sqlglot.exp.DataType.build("INTEGER"))
        extract.replace(replacement)
    with sqlite3.connect(":memory:") as db:
        db.execute("ATTACH DATABASE ':memory:' AS public")
        db.execute("CREATE TABLE public.sales (business_date TEXT, amount REAL)")
        db.executemany("INSERT INTO public.sales VALUES (?, ?)", [("2026-10-01",100),("2026-10-02",20),("2026-10-03",0)])
        columns, rows = _settled(db.execute(tree.sql(dialect="sqlite")))
        assert columns == ["business_date", "ratio"] + (["own"] if standalone else [])
    completed = [100,120,120] if component == "variant" else [100,20,0]
    if formula.startswith("CASE"):
        expected = [completed[0],completed[1],0]
    else:
        expected = [completed[0]/100,completed[1]/20,0 if formula.startswith("COALESCE") else None]
    assert rows == [(f"2026-10-0{index+1}", value, *([completed[index]] if standalone else [])) for index,value in enumerate(expected)]
