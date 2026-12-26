"""Resolve authoring types without replacing native declarations in snapshots."""
from sqlalchemy import select
from sqlalchemy.orm import joinedload

from shared.connector_qualify import is_date_anchor_type
from shared.db.models import DataSource, Dimension, ModelColumn, ModelTable, ProjectConnection
from shared.model_snapshot.import_contracts import SUSPENDED_TIME_DIMENSIONS
from shared.type_family import resolve_source_scalar_type


# Load only the connector, never credentials, alongside a batch of model tables.
TABLE_CONNECTOR = (
    joinedload(ModelTable.source)
    .joinedload(DataSource.project_connection).load_only(ProjectConnection.connection_type)
)


def effective_column_type(table: ModelTable, column: ModelColumn) -> str:
    return resolve_source_scalar_type(column.data_type, table.source.project_connection.connection_type)


async def table_connector(db, table_id):
    return await db.scalar(
        select(ProjectConnection.connection_type)
        .join(DataSource, DataSource.project_connection_id == ProjectConnection.id)
        .join(ModelTable, ModelTable.source_id == DataSource.id)
        .where(ModelTable.id == table_id)
    )


async def column_type(db, column: ModelColumn) -> str:
    return resolve_source_scalar_type(column.data_type, await table_connector(db, column.model_table_id))


async def reconcile_imported_dates(
    db, source: DataSource, connection: ProjectConnection | None, updates: dict,
) -> None:
    """Suspend only enabled roles and restore only those same column bindings."""
    # The source editor replaces the config on save. Carry the suspended roles
    # across those edits, independently of any client-supplied copy.
    key = SUSPENDED_TIME_DIMENSIONS
    saved = source.config.get(key)
    suspended = dict(saved) if isinstance(saved, dict) else {}
    if connection is not None:
        previous = await db.get(ProjectConnection, source.project_connection_id)
        if previous.connection_type != connection.connection_type:
            await _adjust_time_roles(db, source, previous.connection_type, connection.connection_type, suspended)
    if suspended or key in source.config or key in (updates.get("config") or {}):
        config = dict(updates.get("config", source.config) or {})
        config.pop(key, None)
        if suspended:
            config[key] = suspended
        updates["config"] = config


async def _adjust_time_roles(db, source, previous: str, current: str, suspended: dict) -> None:
    rows = await db.execute(
        select(Dimension, ModelColumn.data_type)
        .join(ModelColumn, Dimension.source_column_id == ModelColumn.id)
        .join(ModelTable, ModelColumn.model_table_id == ModelTable.id)
        .where(ModelTable.source_id == source.id, ModelTable.model_id == source.model_id,
               Dimension.model_id == source.model_id)
    )
    for dimension, native in rows:
        before = is_date_anchor_type(resolve_source_scalar_type(native, previous))
        after = is_date_anchor_type(resolve_source_scalar_type(native, current))
        identity = str(dimension.id)
        column = str(dimension.source_column_id)
        if before and not after and dimension.is_time_dim:
            suspended[identity] = column
            dimension.is_time_dim = False
        elif after and not before and suspended.pop(identity, None) == column:
            dimension.is_time_dim = True
