"""Report the static prerequisites of the scheduler's incremental refresh."""
from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.aggregate_connection import is_same_database, resolve_source_connection
from shared.aggregate_incremental import (
    includes_full_refresh_statistics,
    is_source_clock_safe_watermark_type,
    resolve_delete_grain,
    resolve_incremental_column,
)
from shared.connection_scope import resolve_endpoint_connection_for_model
from shared.db.models import (
    AggregateColumn,
    AggregateDefinition,
    DataTarget,
    Dimension,
    Measure,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
)
from shared.semantic.grain_resolver import GrainResolutionError
from shared.semantic.hierarchy_resolver import resolve_aggregate_layout_with_hierarchy_levels
from shared.semantic.materialization_plan import supports
from shared.semantic.variant_columns import is_variant


UnavailableReason = Literal["statistics", "connection", "target", "crossDatabase", "variant", "grain"]


class IncrementalColumnOption(BaseModel):
    id: UUID
    name: str
    label: str


class IncrementalOptions(BaseModel):
    columns: list[IncrementalColumnOption]
    unavailable_reason: UnavailableReason | None = None
    selected_column_id: UUID | None = None


async def incremental_options(
    db: AsyncSession,
    aggregate: AggregateDefinition,
    *,
    column_name: str = "",
    column_id: UUID | None = None,
) -> IncrementalOptions:
    """Evaluate definition eligibility without contacting a source or target.

    Build-specific checks still belong to the running scheduler. For example,
    the first run must establish a full baseline even when the policy qualifies.
    """
    if includes_full_refresh_statistics(aggregate):
        return IncrementalOptions(columns=[], unavailable_reason="statistics")

    target = await db.get(DataTarget, aggregate.target_id)
    if target is None or target.model_id != aggregate.model_id:
        return IncrementalOptions(columns=[], unavailable_reason="connection")
    try:
        target_conn = await resolve_endpoint_connection_for_model(
            db, target, model_id=aggregate.model_id,
        )
        source_conn = await resolve_source_connection(aggregate.model_id, db)
    except ValueError:
        return IncrementalOptions(columns=[], unavailable_reason="connection")
    if not supports(target_conn.connection_type, "incremental_delete_insert"):
        return IncrementalOptions(columns=[], unavailable_reason="target")
    if not is_same_database(source_conn, target_conn):
        return IncrementalOptions(columns=[], unavailable_reason="crossDatabase")

    measures = (await db.scalars(
        select(Measure)
        .join(AggregateColumn, AggregateColumn.measure_id == Measure.id)
        .where(AggregateColumn.aggregate_definition_id == aggregate.id)
    )).all()
    if any(is_variant(measure) for measure in measures):
        return IncrementalOptions(columns=[], unavailable_reason="variant")

    model_id = aggregate.model_id
    tables = list((await db.scalars(select(ModelTable).where(ModelTable.model_id == model_id))).all())
    tables_by_id = {table.id: table for table in tables}
    columns = list((await db.scalars(
        select(ModelColumn).where(ModelColumn.model_table_id.in_(tables_by_id))
    )).all())
    dimensions = list((await db.scalars(select(Dimension).where(Dimension.model_id == model_id))).all())
    udas = list((await db.scalars(
        select(UserDefinedAttribute).where(UserDefinedAttribute.model_id == model_id)
    )).all())
    try:
        layout, _ = await resolve_aggregate_layout_with_hierarchy_levels(
            model_id, db, dimensions,
            grain_names=aggregate.grain or [],
            measure_specs=[], measures=[], tables=tables, columns=columns,
            user_defined_attributes=udas,
        )
    except GrainResolutionError:
        return IncrementalOptions(columns=[], unavailable_reason="grain")

    options = []
    for column in columns:
        if not is_source_clock_safe_watermark_type(column.data_type):
            continue
        if resolve_delete_grain(
            grain_cols=layout.grain_cols,
            watermark_table_id=column.model_table_id,
            watermark_column_name=column.column_name,
        ) is None:
            continue
        table = tables_by_id[column.model_table_id]
        options.append(IncrementalColumnOption(
            id=column.id,
            name=column.column_name,
            label=f"{table.alias or table.display_name}.{column.column_name}",
        ))
    if not options:
        return IncrementalOptions(columns=[], unavailable_reason="grain")
    selected = resolve_incremental_column(column_name, tables, columns, column_id=column_id)
    return IncrementalOptions(
        columns=sorted(options, key=lambda option: (option.label, option.id)),
        selected_column_id=selected.id if selected and any(
            option.id == selected.id for option in options
        ) else None,
    )
