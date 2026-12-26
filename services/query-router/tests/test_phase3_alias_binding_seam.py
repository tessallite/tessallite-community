"""Request-local source graph binding for selected table occurrences."""
from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.ir.logical_query import SemanticBindingError
from src.rewrite.table_resolution import (
    bind_selected_fact_group_graph,
    lookup_selected_table_occurrence,
    _resolve_required_and_base_tables,
)


pytestmark = pytest.mark.unit


MODEL_ID = uuid4()
SOURCE_ID = uuid4()


def _table(table_id, *, table_type="fact", alias_of_table_id=None, alias=None):
    return SimpleNamespace(
        id=table_id,
        model_id=MODEL_ID,
        source_id=SOURCE_ID,
        alias_of_table_id=alias_of_table_id,
        table_type=table_type,
        physical_name="public.sales",
        alias=alias or ("sales_shipments" if alias_of_table_id else "sales"),
    )


def _column(table_id, name, data_type="INTEGER", column_id=None):
    return SimpleNamespace(
        id=column_id or uuid4(),
        model_table_id=table_id,
        column_name=name,
        data_type=data_type,
    )


def _join(left, right, left_column, right_column):
    return SimpleNamespace(
        id=uuid4(),
        left_table_id=left.id,
        right_table_id=right.id,
        left_column_id=left_column.id,
        right_column_id=right_column.id,
        join_type="inner",
        population_participation="undeclared",
    )


def _group(group_id, *table_ids):
    return {
        "id": group_id,
        "table_bindings": [
            {"model_table_id": table_id} for table_id in table_ids
        ],
    }


def _bound(group_id, *groups):
    return SimpleNamespace(
        logical_query=SimpleNamespace(composed_fact_group_id=group_id),
        deployed_shape=SimpleNamespace(fact_groups=list(groups)),
    )


@pytest.fixture
def graph():
    canonical_fact = _table(uuid4(), alias="sales")
    alias_fact = _table(
        uuid4(), alias_of_table_id=canonical_fact.id, alias="sales_shipments",
    )
    canonical_dim = _table(uuid4(), table_type="dim_detail", alias="status")
    alias_dim = _table(
        uuid4(),
        table_type="dim_detail",
        alias_of_table_id=canonical_dim.id,
        alias="forecast_status",
    )

    canonical_fact_key = _column(canonical_fact.id, "status_id")
    canonical_amount = _column(canonical_fact.id, "amount", "NUMERIC")
    alias_fact_key = _column(alias_fact.id, "status_id", column_id=uuid4())
    alias_amount = _column(alias_fact.id, "amount", "DECIMAL", column_id=uuid4())
    canonical_dim_key = _column(canonical_dim.id, "id")
    canonical_label = _column(canonical_dim.id, "label", "TEXT")
    alias_dim_key = _column(alias_dim.id, "id", column_id=uuid4())
    alias_label = _column(alias_dim.id, "label", "VARCHAR", column_id=uuid4())

    alias_fact_key.alias_of_column_id = canonical_fact_key.id
    alias_amount.alias_of_column_id = canonical_amount.id
    alias_dim_key.alias_of_column_id = canonical_dim_key.id
    alias_label.alias_of_column_id = canonical_label.id

    tables = {
        table.id: table
        for table in (canonical_fact, alias_fact, canonical_dim, alias_dim)
    }
    columns = {
        column.id: column
        for column in (
            canonical_fact_key,
            canonical_amount,
            alias_fact_key,
            alias_amount,
            canonical_dim_key,
            canonical_label,
            alias_dim_key,
            alias_label,
        )
    }
    joins = [
        _join(alias_fact, canonical_dim, alias_fact_key, canonical_dim_key),
        _join(canonical_fact, alias_dim, canonical_fact_key, alias_dim_key),
    ]
    return SimpleNamespace(
        tables=tables,
        columns=columns,
        joins=joins,
        canonical_fact=canonical_fact,
        alias_fact=alias_fact,
        canonical_dim=canonical_dim,
        alias_dim=alias_dim,
        canonical_fact_key=canonical_fact_key,
        canonical_amount=canonical_amount,
        alias_fact_key=alias_fact_key,
        alias_amount=alias_amount,
        canonical_dim_key=canonical_dim_key,
        canonical_label=canonical_label,
        alias_dim_key=alias_dim_key,
        alias_label=alias_label,
    )


def _bind(graph, bound, *, column_ids=(), uda_ids=(), udas=None):
    return bind_selected_fact_group_graph(
        bound,
        graph.tables,
        graph.joins,
        graph.columns,
        referenced_column_ids=column_ids,
        referenced_uda_ids=uda_ids,
        uda_by_id=udas or {},
    )


def test_alias_scope_overlays_inherited_columns_and_retains_actual_join_ids(graph):
    group_id = uuid4()
    bound = _bound(
        group_id,
        _group(group_id, graph.alias_fact.id, graph.canonical_dim.id),
    )

    (
        selected_ids,
        anchor,
        scoped_joins,
        scoped_tables,
        bound_columns,
        selected_occurrences,
    ) = _bind(graph, bound, column_ids=[graph.canonical_amount.id])

    assert selected_ids == {graph.alias_fact.id, graph.canonical_dim.id}
    assert anchor is None
    assert set(scoped_tables) == selected_ids
    assert scoped_tables[graph.alias_fact.id] is graph.alias_fact
    assert len(scoped_joins) == 1
    assert scoped_joins[0].left_table_id == graph.alias_fact.id
    assert scoped_joins[0].left_column_id == graph.alias_fact_key.id
    assert scoped_joins[0].right_table_id == graph.canonical_dim.id
    assert scoped_joins[0].right_column_id == graph.canonical_dim_key.id
    assert bound_columns[graph.canonical_amount.id] is graph.alias_amount
    assert bound_columns[graph.alias_amount.id] is graph.alias_amount
    assert selected_occurrences[graph.canonical_fact.id] is graph.alias_fact
    assert lookup_selected_table_occurrence(
        graph.canonical_fact.id, scoped_tables, selected_occurrences,
    ) is graph.alias_fact
    # The graph rows and caller-owned maps remain unchanged after binding.
    assert graph.columns[graph.canonical_amount.id] is graph.canonical_amount
    assert graph.tables[graph.canonical_fact.id] is graph.canonical_fact


def test_canonical_and_alias_requests_are_isolated_on_one_graph(graph):
    canonical_group = uuid4()
    alias_group = uuid4()
    canonical_bound = _bound(
        canonical_group,
        _group(canonical_group, graph.canonical_fact.id, graph.canonical_dim.id),
    )
    alias_bound = _bound(
        alias_group,
        _group(alias_group, graph.alias_fact.id, graph.canonical_dim.id),
    )

    canonical_result = _bind(
        graph, canonical_bound, column_ids=[graph.canonical_amount.id],
    )
    alias_result = _bind(
        graph, alias_bound, column_ids=[graph.canonical_amount.id],
    )

    assert canonical_result[4][graph.canonical_amount.id] is graph.canonical_amount
    assert alias_result[4][graph.canonical_amount.id] is graph.alias_amount
    assert canonical_result[5][graph.canonical_fact.id] is graph.canonical_fact
    assert alias_result[5][graph.canonical_fact.id] is graph.alias_fact
    assert graph.columns[graph.canonical_amount.id] is graph.canonical_amount
    assert graph.tables[graph.canonical_fact.id] is graph.canonical_fact


def test_inherited_uda_owner_uses_selected_alias_without_mutating_uda(graph):
    group_id = uuid4()
    uda_id = uuid4()
    uda = SimpleNamespace(
        id=uda_id,
        table_id=graph.canonical_fact.id,
        expression="amount * 2",
        output_data_type="NUMERIC",
    )
    bound = _bound(
        group_id,
        _group(group_id, graph.alias_fact.id, graph.canonical_dim.id),
    )

    result = _bind(graph, bound, uda_ids=[uda_id], udas={uda_id: uda})
    selected_tables = result[3]
    selected_occurrences = result[5]

    assert selected_occurrences[graph.canonical_fact.id] is graph.alias_fact
    assert lookup_selected_table_occurrence(
        uda.table_id, selected_tables, selected_occurrences,
    ) is graph.alias_fact
    assert uda.table_id == graph.canonical_fact.id
    assert graph.tables[graph.canonical_fact.id] is graph.canonical_fact


def test_repeated_qualified_dimension_occurrences_keep_direct_physical_ids(graph):
    group_id = uuid4()
    bound = _bound(
        group_id,
        _group(
            group_id,
            graph.canonical_fact.id,
            graph.canonical_dim.id,
            graph.alias_dim.id,
        ),
    )

    result = _bind(graph, bound, column_ids=[graph.alias_dim_key.id])
    bound_columns = result[4]
    selected_occurrences = result[5]

    assert set(result[3]) == {
        graph.canonical_fact.id,
        graph.canonical_dim.id,
        graph.alias_dim.id,
    }
    assert bound_columns[graph.alias_dim_key.id] is graph.alias_dim_key
    assert bound_columns[graph.canonical_dim_key.id] is graph.canonical_dim_key
    assert graph.canonical_dim.id not in selected_occurrences
    assert graph.alias_dim.id not in selected_occurrences


def test_repeated_family_does_not_guess_for_an_inherited_canonical_leaf(graph):
    group_id = uuid4()
    bound = _bound(
        group_id,
        _group(
            group_id,
            graph.alias_fact.id,
            graph.canonical_dim.id,
            graph.alias_dim.id,
        ),
    )

    result = _bind(graph, bound, column_ids=[graph.canonical_dim_key.id])

    # Both occurrences are selected, so the seam leaves this family unbound
    # rather than guessing which physical occurrence an inherited leaf meant.
    assert result[4][graph.canonical_dim_key.id] is graph.canonical_dim_key
    assert graph.canonical_dim.id in result[3]
    assert graph.canonical_dim.id not in result[5]


def test_repeated_family_refuses_unqualified_leaf_at_required_table_boundary(graph):
    second_alias_dim = _table(
        uuid4(),
        table_type="dim_detail",
        alias_of_table_id=graph.canonical_dim.id,
        alias="forecast_status_2",
    )
    second_alias_key = _column(second_alias_dim.id, "id", column_id=uuid4())
    second_alias_label = _column(
        second_alias_dim.id, "label", "VARCHAR", column_id=uuid4(),
    )
    graph.tables[second_alias_dim.id] = second_alias_dim
    graph.columns[second_alias_key.id] = second_alias_key
    graph.columns[second_alias_label.id] = second_alias_label
    group_id = uuid4()
    bound = _bound(
        group_id,
        _group(
            group_id,
            graph.alias_fact.id,
            graph.alias_dim.id,
            second_alias_dim.id,
        ),
    )
    bound.resolved_dimensions = [SimpleNamespace(
        name="status", source_column_id=graph.canonical_dim_key.id,
    )]
    bound.resolved_measures = [SimpleNamespace(
        name="amount", source_column_id=graph.alias_amount.id,
    )]
    result = _bind(
        graph,
        bound,
        column_ids=[graph.canonical_dim_key.id, graph.alias_amount.id],
    )

    with pytest.raises(SemanticBindingError, match="outside the selected fact group"):
        _resolve_required_and_base_tables(
            bound,
            result[4],
            result[3],
            {},
            {"status": bound.resolved_dimensions[0]},
            set(),
            set(),
            [],
            {},
            None,
            False,
            joins=result[2],
            fact_group_table_ids=result[0],
            selected_table_occurrences=result[5],
        )


def test_invalid_single_alias_is_translated_to_source_binding_error(graph):
    graph.alias_amount.data_type = "DATE"
    group_id = uuid4()
    bound = _bound(
        group_id,
        _group(group_id, graph.alias_fact.id, graph.canonical_dim.id),
    )

    with pytest.raises(SemanticBindingError, match="incompatible type"):
        _bind(graph, bound, column_ids=[graph.canonical_amount.id])
