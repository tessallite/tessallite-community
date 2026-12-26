"""
Shared helpers for resolving column names to ModelColumn records.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import DataSource, ModelColumn, ModelTable, ProjectConnection
from shared.schema_drift.remediation import canonical_alias_column, link_discovered_alias_column
from shared.semantic.model_table_alias import (
    ModelTableAliasError,
    validate_alias_columns,
)
from src.api._scope import ensure_ref_in_model

ConnectionRevision = tuple[UUID, datetime]
SourceColumns = dict[tuple[UUID, str, ConnectionRevision], set[str]]


@dataclass(frozen=True)
class _JoinColumnIdentity:
    table_id: UUID
    source_id: UUID
    physical_name: str
    table_type: str
    column_id: UUID

    @classmethod
    def from_rows(cls, table: ModelTable, column: ModelColumn) -> _JoinColumnIdentity:
        return cls(table.id, table.source_id, table.physical_name, table.table_type, column.id)


@dataclass(frozen=True)
class JoinColumnProof:
    occurrence: _JoinColumnIdentity | None
    canonical: _JoinColumnIdentity
    connection_revision: ConnectionRevision


def dimension_high_cardinality(
    cardinality_estimate: int | None, row_count_estimate: int | None,
) -> bool | None:
    """Return the dimension warning when both estimates are available."""
    if cardinality_estimate is None or row_count_estimate is None or row_count_estimate <= 0:
        return None
    return (cardinality_estimate / row_count_estimate) > 0.5


async def resolve_column(
    db: AsyncSession,
    table_id: UUID,
    column_name: str,
    data_type: str = "unknown",
    *,
    model_id: UUID,
    project_id: UUID,
    field_name: str = "source_table_id",
) -> ModelColumn:
    """Resolve or register a measure or dimension's column in the path model."""
    table, col = await _find_column(
        db, table_id, column_name, model_id=model_id, project_id=project_id,
        field_name=field_name,
    )
    new_column = col is None
    if new_column:
        col = ModelColumn(
            model_table_id=table_id,
            column_name=column_name,
            data_type=data_type,
            is_nullable=True,
        )
    elif col.data_type == "unknown" and data_type != "unknown":
        col.data_type = data_type
    try:
        await link_discovered_alias_column(db, table, col)
    except ModelTableAliasError as exc:
        raise _invalid_alias_column(table, exc) from exc
    if new_column:
        db.add(col)
    await db.flush()
    return col


async def _find_column(
    db: AsyncSession, table_id: UUID, column_name: str | None, *,
    model_id: UUID, project_id: UUID, field_name: str,
) -> tuple[ModelTable, ModelColumn | None]:
    table = await ensure_ref_in_model(
        db,
        ModelTable,
        ref_id=table_id,
        model_id=model_id,
        project_id=project_id,
        field_name=field_name,
        required=True,
        noun="a table in this model",
        error_code="TABLE_NOT_IN_MODEL",
    )
    result = await db.execute(
        select(ModelColumn).where(
            ModelColumn.model_table_id == table_id,
            ModelColumn.column_name == column_name,
        )
    )
    return table, result.scalar_one_or_none()


async def resolve_registered_column(
    db: AsyncSession, table_id: UUID, column_name: str, *, model_id: UUID, project_id: UUID,
) -> tuple[ModelTable, ModelColumn]:
    table, column = await _find_column(
        db, table_id, column_name, model_id=model_id, project_id=project_id,
        field_name="source_table_id",
    )
    if column is None or getattr(column, "drift_removed", False):
        raise _unsynced_column(table, column_name)
    return table, column


async def discover_model_table_columns(
    *, project_id: UUID, model_id: UUID, table_id: UUID, bearer: str,
    include_metadata: bool = False,
) -> list[dict]:
    from src.api.connections import _connection_introspect_via_router

    payload: dict[str, str | bool] = {
        "project_id": str(project_id),
        "model_id": str(model_id),
        "model_table_id": str(table_id),
    }
    if include_metadata:
        payload["include_metadata"] = True
    return await _connection_introspect_via_router("discover-columns", payload, bearer)


def _registered_table_connection(table: ModelTable, project_id: UUID, *columns):
    return (
        select(*columns).select_from(ProjectConnection)
        .join(DataSource, DataSource.project_connection_id == ProjectConnection.id)
        .where(
            DataSource.id == table.source_id,
            DataSource.model_id == table.model_id,
            ProjectConnection.project_id == project_id,
        )
    )


async def discovery_connection_revision(
    db: AsyncSession, table: ModelTable, *, project_id: UUID,
) -> ConnectionRevision | None:
    """Read the registered source's connection identity and revision."""
    return (await db.execute(_registered_table_connection(
        table, project_id, ProjectConnection.id, ProjectConnection.updated_at,
    ))).tuples().one_or_none()


async def registered_table_connection_type(
    db: AsyncSession, table: ModelTable, *, project_id: UUID,
) -> str | None:
    """Read the source type without loading or decrypting connection credentials."""
    return await db.scalar(_registered_table_connection(table, project_id, ProjectConnection.connection_type))


async def lock_discovery_connections(
    db: AsyncSession, *, project_id: UUID, revisions: Iterable[ConnectionRevision],
) -> None:
    """Fence discovered connections in ID order before rechecking their revisions."""
    connection_ids = {connection_id for connection_id, _ in revisions}
    if connection_ids:
        await db.execute(
            select(ProjectConnection.id)
            .where(
                ProjectConnection.project_id == project_id,
                ProjectConnection.id.in_(connection_ids),
            )
            .order_by(ProjectConnection.id)
            .with_for_update(read=True, of=ProjectConnection)
        )


async def _registered_join_column(
    db: AsyncSession, table_id: UUID, column_name: str | None, *,
    model_id: UUID, project_id: UUID, field_name: str,
) -> tuple[ModelTable, ModelColumn, ModelColumn, JoinColumnProof]:
    try:
        table, col = await _find_column(
            db, table_id, column_name, model_id=model_id, project_id=project_id,
            field_name=field_name,
        )
    except HTTPException as exc:
        side = field_name.removesuffix("_table_id").capitalize()
        raise HTTPException(status_code=404, detail=f"{side} table not found") from exc
    if col is None or col.drift_removed:
        raise _unsynced_column(table, column_name)

    source_table, source_col = table, col
    if table.alias_of_table_id is not None:
        try:
            source_table, source_col = await canonical_alias_column(db, table, col.column_name)
            if source_col is None or source_col.drift_removed:
                raise ModelTableAliasError("no active canonical column with that name")
            if col.alias_of_column_id not in (None, source_col.id):
                raise ModelTableAliasError("alias column does not copy its canonical column")
        except ModelTableAliasError as exc:
            raise _invalid_alias_column(table, exc) from exc
    connection_revision = await discovery_connection_revision(db, source_table, project_id=project_id)
    if connection_revision is None:
        raise HTTPException(status_code=404, detail="Source connection not found")
    return table, col, source_col, JoinColumnProof(
        _JoinColumnIdentity.from_rows(table, col),
        _JoinColumnIdentity.from_rows(source_table, source_col),
        connection_revision,
    )


def _unsynced_column(table: ModelTable, column_name: str | None) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={
            "error_code": "COLUMN_NOT_IN_TABLE",
            "message": (
                f"Column {column_name!r} is not a synced source column "
                f"on table {table.physical_name!r}."
            ),
        },
    )


def _invalid_alias_column(table: ModelTable, exc: ModelTableAliasError) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={
            "error_code": "INVALID_ALIAS_COLUMN",
            "message": f"Sync columns for table {table.physical_name!r}: {exc}.",
        },
    )


async def discover_join_column(
    db: AsyncSession, table_id: UUID, column_name: str | None, *,
    model_id: UUID, project_id: UUID, field_name: str, bearer: str,
    source_columns: SourceColumns, for_new_alias: bool = False,
) -> JoinColumnProof:
    """Read the registration and source before taking the model lock."""
    table, _, _, proof = await _registered_join_column(
        db, table_id, column_name, model_id=model_id,
        project_id=project_id, field_name=field_name,
    )
    # Legacy authoring could register a name without discovery, and subsequent
    # measure or dimension authoring could assign it a non-unknown type.
    # Verify against the catalogue once per physical table in this write.
    source_key = (table.source_id, table.physical_name, proof.connection_revision)
    if source_key not in source_columns:
        try:
            discovered = await discover_model_table_columns(
                project_id=project_id, model_id=model_id, bearer=bearer,
                table_id=proof.canonical.table_id,
            )
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=503,
                detail="Join columns could not be verified. Retry when source discovery is available.",
            ) from exc
        source_columns[source_key] = {row["column_name"] for row in discovered}
    if column_name not in source_columns[source_key]:
        raise _unsynced_column(table, column_name)
    if for_new_alias:
        return JoinColumnProof(None, proof.canonical, proof.connection_revision)
    return proof


def join_definition_changed() -> HTTPException:
    return HTTPException(status_code=409, detail="The join definition changed during source discovery. Retry the save.")


async def resolve_join_column(
    db: AsyncSession, table_id: UUID, column_name: str | None, *,
    model_id: UUID, project_id: UUID, field_name: str, proof: JoinColumnProof,
) -> tuple[ModelTable, ModelColumn]:
    """Re-read the proof under the model lock before repairing an alias link."""
    try:
        table, col, canonical, current = await _registered_join_column(
            db, table_id, column_name, model_id=model_id,
            project_id=project_id, field_name=field_name,
        )
    except HTTPException as exc:
        raise join_definition_changed() from exc
    if current.canonical != proof.canonical or current.connection_revision != proof.connection_revision:
        raise join_definition_changed()
    if proof.occurrence is not None:
        if current.occurrence != proof.occurrence:
            raise join_definition_changed()
    elif table.alias_of_table_id != proof.canonical.table_id or col.alias_of_column_id != canonical.id:
        raise join_definition_changed()
    try:
        if table.alias_of_table_id is not None:
            if col.alias_of_column_id is None:
                col.alias_of_column_id = canonical.id
            # Repair an unknown copy from its stored source. Only a column
            # sync can enrich the canonical type for the whole alias family.
            if col.data_type == "unknown":
                col.data_type = canonical.data_type
            validate_alias_columns([canonical], [col])
    except ModelTableAliasError as exc:
        raise _invalid_alias_column(table, exc) from exc
    return table, col
