"""Request-local physical binding for explicit ModelTable aliases."""
from __future__ import annotations

import types
import uuid

import pytest

from shared.semantic.model_table_alias import (
    ModelTableAliasError,
    resolve_selected_table_occurrences,
)


pytestmark = pytest.mark.unit

MODEL_ID = uuid.uuid4()
SOURCE_ID = uuid.uuid4()
CANONICAL_ID = uuid.uuid4()
ALIAS_ID = uuid.uuid4()
SOURCE_COLUMN_IDS = {"order_id": uuid.uuid4(), "amount": uuid.uuid4()}


def _table(table_id, *, alias_of_table_id=None):
    return types.SimpleNamespace(
        id=table_id,
        model_id=MODEL_ID,
        source_id=SOURCE_ID,
        alias_of_table_id=alias_of_table_id,
        table_type="fact",
        physical_name="public.orders",
        alias="orders" if alias_of_table_id is None else "orders_shipments",
        display_name="Orders",
    )


def _column(table_id, name, data_type, column_id=None):
    return types.SimpleNamespace(
        id=column_id or (SOURCE_COLUMN_IDS[name] if table_id == CANONICAL_ID else uuid.uuid4()),
        model_table_id=table_id,
        alias_of_column_id=SOURCE_COLUMN_IDS.get(name) if table_id == ALIAS_ID else None,
        column_name=name,
        data_type=data_type,
    )


def _graph(*, alias_columns=None):
    canonical = _table(CANONICAL_ID)
    alias = _table(ALIAS_ID, alias_of_table_id=CANONICAL_ID)
    canonical_columns = [
        _column(CANONICAL_ID, "order_id", "INTEGER"),
        _column(CANONICAL_ID, "amount", "NUMERIC"),
    ]
    if alias_columns is None:
        alias_columns = [
            _column(ALIAS_ID, "order_id", "BIGINT"),
            _column(ALIAS_ID, "amount", "DECIMAL"),
        ]
    tables = {canonical.id: canonical, alias.id: alias}
    columns = {
        column.id: column
        for column in [*canonical_columns, *alias_columns]
    }
    return tables, columns, canonical, alias, canonical_columns, alias_columns


def test_canonical_occurrence_maps_tables_and_columns_to_themselves():
    tables, columns, canonical, _alias, canonical_columns, _alias_columns = _graph()

    resolved_columns, resolved_tables = resolve_selected_table_occurrences(
        tables, columns, [canonical.id]
    )

    assert resolved_tables == {canonical.id: canonical}
    assert resolved_columns == {
        column.id: column for column in canonical_columns
    }
    assert all(resolved_columns[column.id] is column for column in canonical_columns)


def test_alias_occurrence_maps_canonical_ids_to_original_alias_objects():
    tables, columns, canonical, alias, canonical_columns, alias_columns = _graph()

    resolved_columns, resolved_tables = resolve_selected_table_occurrences(
        tables, columns, [str(alias.id)]
    )

    assert resolved_tables == {canonical.id: alias}
    assert set(resolved_columns) == {column.id for column in canonical_columns}
    for canonical_column, alias_column in zip(canonical_columns, alias_columns):
        assert resolved_columns[canonical_column.id] is alias_column
        assert resolved_columns[canonical_column.id].id == alias_column.id


@pytest.mark.parametrize("bad_link", [None, "foreign", "duplicate"])
def test_alias_identity_cannot_be_recovered_from_same_column_names(bad_link):
    """Bug-11754: matching physical names never overrides source identity."""
    tables, columns, _canonical, alias, canonical_columns, alias_columns = _graph()
    alias_columns[0].display_name = "Renamed display"
    resolve_selected_table_occurrences(tables, columns, [alias.id])
    alias_columns[0].alias_of_column_id = (
        canonical_columns[1].id if bad_link == "duplicate" else
        uuid.uuid4() if bad_link == "foreign" else None
    )
    with pytest.raises(ModelTableAliasError):
        resolve_selected_table_occurrences(tables, columns, [alias.id])


def test_alias_missing_column_fails_through_existing_column_validator():
    _tables, _columns, _canonical, _alias, _canonical_columns, alias_columns = _graph()
    tables, columns, _canonical, alias, _canonical_columns, _alias_columns = _graph(
        alias_columns=alias_columns[:1]
    )

    with pytest.raises(ModelTableAliasError, match="missing canonical"):
        resolve_selected_table_occurrences(tables, columns, [alias.id])


def test_alias_incompatible_column_type_fails_through_existing_column_validator():
    alias_columns = [
        _column(ALIAS_ID, "order_id", "BIGINT"),
        _column(ALIAS_ID, "amount", "DATE"),
    ]
    tables, columns, _canonical, alias, _canonical_columns, _alias_columns = _graph(
        alias_columns=alias_columns
    )

    with pytest.raises(ModelTableAliasError, match="incompatible type"):
        resolve_selected_table_occurrences(tables, columns, [alias.id])


def test_repeated_canonical_family_is_ambiguous_and_fails_closed():
    tables, columns, canonical, alias, _canonical_columns, _alias_columns = _graph()

    with pytest.raises(ModelTableAliasError, match="more than one occurrence"):
        resolve_selected_table_occurrences(
            tables, columns, [canonical.id, alias.id]
        )


def test_table_and_column_maps_must_retain_id_to_row_identity():
    tables, columns, canonical, _alias, _canonical_columns, _alias_columns = _graph()
    mismatched_table_key = uuid.uuid4()
    with pytest.raises(ModelTableAliasError, match="ModelTable map key"):
        resolve_selected_table_occurrences(
            {mismatched_table_key: canonical}, columns, [canonical.id]
        )

    mismatched_column_key = uuid.uuid4()
    with pytest.raises(ModelTableAliasError, match="ModelColumn map key"):
        resolve_selected_table_occurrences(
            tables, {mismatched_column_key: next(iter(columns.values()))},
            [canonical.id],
        )


def test_two_selections_share_graph_without_mutating_canonical_objects():
    tables, columns, canonical, alias, canonical_columns, alias_columns = _graph()
    table_state = {
        table_id: (
            table.id,
            table.alias_of_table_id,
            table.physical_name,
            table.alias,
        )
        for table_id, table in tables.items()
    }
    column_state = {
        column_id: (
            column.id,
            column.model_table_id,
            column.column_name,
            column.data_type,
        )
        for column_id, column in columns.items()
    }

    alias_columns_result, alias_tables_result = resolve_selected_table_occurrences(
        tables, columns, [alias.id]
    )
    canonical_columns_result, canonical_tables_result = (
        resolve_selected_table_occurrences(tables, columns, [canonical.id])
    )

    assert alias_tables_result[canonical.id] is alias
    assert canonical_tables_result[canonical.id] is canonical
    assert all(
        alias_columns_result[canonical_column.id] is alias_column
        for canonical_column, alias_column in zip(canonical_columns, alias_columns)
    )
    assert all(
        canonical_columns_result[canonical_column.id] is canonical_column
        for canonical_column in canonical_columns
    )
    assert {
        table_id: (
            table.id,
            table.alias_of_table_id,
            table.physical_name,
            table.alias,
        )
        for table_id, table in tables.items()
    } == table_state
    assert {
        column_id: (
            column.id,
            column.model_table_id,
            column.column_name,
            column.data_type,
        )
        for column_id, column in columns.items()
    } == column_state
