"""Authoring options for a physical key in a declared fact group."""
from collections import defaultdict
from uuid import UUID

from sqlalchemy import select

from shared.db.models import Dimension, FactGroup, FactGroupTableBinding, ModelColumn, ModelTable
from shared.semantic.conformed_binding import canonical_conformed_key_type, conformed_key_kind
from shared.semantic.model_table_alias import ModelTableAliasError, resolve_selected_table_occurrences


async def binding_key_types(db, model_id: UUID) -> dict[UUID, dict[UUID, str]]:
    """The dimensions each fact group can key by, including explicit alias copies."""
    tables = {
        table.id: table for table in (await db.execute(
            select(ModelTable).where(ModelTable.model_id == model_id)
        )).scalars().all()
    }
    columns = {
        column.id: column for column in (await db.execute(
            select(ModelColumn).where(ModelColumn.model_table_id.in_(tables))
        )).scalars().all()
    }
    dimensions = (await db.execute(
        select(Dimension.id, Dimension.source_column_id).where(Dimension.model_id == model_id)
    )).all()
    by_group: dict[UUID, list[UUID]] = defaultdict(list)
    for group_id, table_id in (await db.execute(
        select(FactGroup.id, FactGroupTableBinding.model_table_id)
        .join(FactGroupTableBinding, FactGroupTableBinding.fact_group_id == FactGroup.id)
        .where(FactGroup.model_id == model_id)
    )).all():
        by_group[group_id].append(table_id)

    options: dict[UUID, dict[UUID, str]] = {}
    for group_id, selected in by_group.items():
        selected_ids = set(selected)
        try:
            occurrences, _ = resolve_selected_table_occurrences(tables, columns, selected)
        except ModelTableAliasError:
            # A broken alias cannot prove inheritance. Dimensions backed by
            # an explicit occurrence can still be repaired through the editor.
            occurrences = {}
        keys = {}
        for dimension_id, column_id in dimensions:
            column = columns.get(column_id)
            if column is None or column.drift_removed:
                continue
            occurrence = (
                column if column.model_table_id in selected_ids else occurrences.get(column_id)
            )
            if occurrence is None or occurrence.drift_removed:
                continue
            kind = conformed_key_kind(column.data_type)
            if kind is not None and (
                canonical_conformed_key_type(column.data_type)
                == canonical_conformed_key_type(occurrence.data_type)
            ):
                keys[dimension_id] = kind
        options[group_id] = keys
    return options
