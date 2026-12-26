"""Whole-table source invalidation and the generation fence for refresh writers.

The tenant database owns both the invalidation and its pending refresh. The
model definition lock serializes the event with build finalization. Refreshes
capture the current generation before reading source rows and consume only
requests they could have satisfied. An unsuccessful build leaves the request
on the artifact for the scheduler.
"""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlglot
from sqlalchemy import String, case, func, null, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from shared.aggregate_connection import model_ids_for_source_connection
from shared.config.source_db import resolve_connection_bq_project
from shared.connector_qualify import CONNECTOR_TO_SQLGLOT_DIALECT, physical_table_key, safe_ident
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    AggregateDefinition,
    AggregateRefreshRun,
    DataSource,
    Model,
    ModelTable,
    ModelVersion,
    NamedQuery,
    NamedQueryArtifact,
    NamedQueryRefreshRun,
    PocketDefinition,
    PocketRefreshRun,
    ProjectConnection,
)
from shared.model_refresh_epoch import bump_data_epoch
from shared.schemas.connection_type import normalize_connection_type

SOURCE_UPDATE_REASON = "source_update"


class InvalidSourceUpdateTable(ValueError):
    """An event input is not a whole-table identifier in the source dialect."""


class SourceUpdatedDuringRefresh(ValueError):
    """The build started before the whole-table update it would replace."""


@dataclass(frozen=True)
class SourceInvalidation:
    invalidated_at: datetime
    last_refreshed_at: datetime | None


def physical_source_tables(
    sql: str | None, connector: str = "postgresql", *, source_connector: str | None = None,
) -> list[str] | None:
    """Physical leaves of the governed source SQL, excluding CTE references."""
    if not sql:
        return None
    try:
        tree = sqlglot.parse_one(sql, read=CONNECTOR_TO_SQLGLOT_DIALECT.get(connector, connector))
        if tree is None:
            return None
        tables = {
            ".".join(safe_ident(part) for part in physical_table_key(source, source_connector or connector))
            for scope in traverse_scope(tree)
            for _, source in scope.selected_sources.values()
            if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier)
        }
    except (ValueError, sqlglot.errors.SqlglotError):
        return None
    return sorted(tables) or None


def _registered_table_keys(
    tables: list[str], connector: str, default_project: str,
) -> set[tuple[str, ...]]:
    return {
        physical_table_key(table, connector, default_project=default_project, registered=True)
        for table in tables
    }


def _artifact_scope(model_id: UUID):
    """Artifact and refresh-run owners in the model's live scope."""
    return (
        ("aggregates", AggregateDefinition, AggregateDefinition.model_id == model_id,
         AggregateRefreshRun, AggregateRefreshRun.aggregate_definition_id, AggregateDefinition.id),
        ("pockets", PocketDefinition, PocketDefinition.model_id == model_id,
         PocketRefreshRun, PocketRefreshRun.pocket_definition_id, PocketDefinition.id),
        ("named_queries", NamedQueryArtifact, NamedQueryArtifact.named_query_id.in_(
            select(NamedQuery.id).where(NamedQuery.model_id == model_id)
        ), NamedQueryRefreshRun, NamedQueryRefreshRun.named_query_id, NamedQueryArtifact.named_query_id),
    )


def active_artifact(kind: Any):
    """Select published artifacts eligible for source-update processing."""
    if kind is AggregateDefinition:
        from shared.materialization.status import AWAITING_REVIEW, RETIRED

        return kind.retired_at.is_(None) & kind.status.not_in((AWAITING_REVIEW, RETIRED))
    return kind.retired_at.is_(None)


async def capture_source_update_epoch(db: AsyncSession, model_id: UUID) -> int:
    result = await db.execute(select(Model.source_update_epoch).where(Model.id == model_id))
    return result.scalar_one_or_none() or 0


def source_update_previous_refresh_time(previous: Any, fallback: datetime | None) -> datetime | None:
    """Read the original generation's timestamp, with a fallback for older rows."""
    value = previous.get("refreshed_at") if isinstance(previous, dict) else None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None:
                return parsed
        except ValueError:
            pass
    return fallback


async def register_source_update_build(
    db: AsyncSession, artifact: Any, model_id: UUID, run_id: UUID, connection_id: UUID | None,
    tables: list[str] | None, *, started_epoch: int | None = None,
) -> int:
    """Commit the run and its conservative footprint together under the model lock.

    An unresolved connection uses all registered sources for the model. Later
    compilation can narrow the footprint without moving the start epoch.
    """
    await acquire_model_definition_lock(db, model_id)
    epoch = started_epoch if started_epoch is not None else await capture_source_update_epoch(db, model_id)
    artifact.source_update_build = {
        "epoch": epoch,
        "run_id": str(run_id),
        "connection_id": str(connection_id) if connection_id is not None else None,
        "tables": tables,
    }
    await db.commit()
    return epoch


async def assert_source_update_current(
    db: AsyncSession, kind: Any, artifact_id: UUID, model_id: UUID, captured_epoch: int, *, full: bool,
) -> bool:
    """Call under the existing model finalization lock, before any success write."""
    result = await db.execute(
        select(kind.source_update_epoch, kind.source_update_build, Model.source_update_epoch)
        .select_from(kind).join(Model, Model.id == model_id).where(kind.id == artifact_id)
    )
    row = result.one_or_none()
    if row is None:
        raise SourceUpdatedDuringRefresh("The build no longer has a live publication record.")
    pending, build, current_epoch = row
    # A newer model epoch without a matching request is safe only if this
    # build's dependency registration was visible to the event transaction.
    if ((pending is not None and (pending > captured_epoch or not full))
            or (current_epoch != captured_epoch and (not build or build.get("epoch") != captured_epoch))):
        raise SourceUpdatedDuringRefresh("A source table changed. A new full refresh is required.")
    return pending is not None


async def fence_aggregate_builds(db: AsyncSession, model_id: UUID, aggregates: list[Any]) -> None:
    """Refuse every build that started before a change to what these aggregates read.

    For a model or source change that outdates stored rows without a source
    update event: a source column removed or retyped, or a calendar rebuilt.
    The model's generation moves, so an aggregate creation in flight is refused,
    and each aggregate carries a pending request at the new generation, so a
    refresh in flight cannot publish and the scheduler rebuilds it. Call under
    the model definition lock, which serializes this with build registration and finalization.
    """
    epoch = await bump_data_epoch(db, model_id, source_update=True)
    if epoch is None or not aggregates:
        return
    # A request that is already pending keeps its own servable record; a new one
    # leaves ``source_update_was_servable`` unset, so no route reports it.
    now = await db.scalar(select(func.clock_timestamp()))
    for aggregate in aggregates:
        if aggregate.source_update_epoch is None:
            aggregate.source_invalidated_at = now
        aggregate.source_update_epoch = epoch
        aggregate.source_update_retry_at = None


async def complete_source_update(db: AsyncSession, artifact: Any) -> None:
    """Clear a proved pending request in the successful finalization transaction."""
    kind = type(artifact)
    fields = {}
    if kind in (PocketDefinition, NamedQueryArtifact):
        fields["source_update_previous_manifest"] = None
    await db.execute(
        update(kind).where(kind.id == artifact.id).values(
            source_update_epoch=None, source_invalidated_at=None, source_update_retry_at=None,
            source_update_was_servable=None, **fields,
        )
    )


async def record_source_update(
    db: AsyncSession, connection_id: UUID, tables: list[str],
    *, published_readers: Collection[UUID] | None = None,
) -> dict[str, list[str]] | None:
    """Invalidate and queue matching artifacts in the caller's audit transaction.

    Calendar extension supplies published readers and every spelling it proved,
    in this connection's source session, to name the extended storage. Those
    spellings are compared as written, as governed queries read them.
    """
    if await db.scalar(select(ProjectConnection.id).where(ProjectConnection.id == connection_id)) is None:
        return None

    # Include deployed-only readers whose live source row remains registered.
    registered_models = await db.scalars(
        select(DataSource.model_id).where(DataSource.project_connection_id == connection_id)
    )
    model_ids = sorted(
        set(registered_models) | set(await model_ids_for_source_connection(connection_id, db))
        | set(published_readers or ())
    )
    for model_id in model_ids:
        await acquire_model_definition_lock(db, model_id)
    # The finalizers take this lock after their model lock, in the same order.
    connection = await db.scalar(
        select(ProjectConnection).where(ProjectConnection.id == connection_id).with_for_update()
    )
    if connection is None:
        return None
    connector = normalize_connection_type(connection.connection_type) or connection.connection_type
    default_project = (resolve_connection_bq_project(connection) or "") if connector == "bigquery" else ""
    try:
        registered_event_keys = [
            physical_table_key(table, connector, default_project=default_project, registered=True)
            for table in tables
        ]
        sql_event_keys = registered_event_keys if published_readers is not None else [
            physical_table_key(table, connector, default_project=default_project) for table in tables
        ]
    except (ValueError, sqlglot.errors.SqlglotError) as exc:
        raise InvalidSourceUpdateTable("Provide physical names for whole source tables.") from exc

    affected = {"models": [], "aggregates": [], "pockets": [], "named_queries": []}
    now = await db.scalar(select(func.clock_timestamp()))
    for model_id in model_ids:
        model_matches, by_family = await footprint_artifacts(
            db, model_id, connection_id, connector, default_project, sql_event_keys, registered_event_keys,
            deployed_sources=published_readers is not None,
            published_reader=model_id in (published_readers or ()),
        )
        if not model_matches and not by_family:
            continue
        epoch = await bump_data_epoch(db, model_id, source_update=True)
        if epoch is None:
            continue
        affected["models"].append(str(model_id))
        for family, kind, ids in by_family:
            await mark_source_update(db, kind, ids, epoch, now)
            affected[family].extend(str(artifact_id) for artifact_id in ids)
    return affected


async def footprint_artifacts(
    db: AsyncSession, model_id: UUID, connection_id: UUID, connector: str, default_project: str,
    sql_event_keys: list[tuple[str, ...]], registered_event_keys: list[tuple[str, ...]],
    *, deployed_sources: bool = False, published_reader: bool = False,
) -> tuple[bool, list[tuple[str, Any, list]]]:
    """The model's live artifacts built from the named tables of one connection, by family,
    and whether the model registers one of them.

    A footprint is the tables a build read (``built_from_source_tables``, or the tables of a
    build still running); a legacy or unprovable footprint uses the registered model tables,
    live and deployed, as the safe upper bound.  The one selection for a source update event
    and for a detected change to a source table's columns (schema drift).
    """
    live_sources = select(ModelTable.source_id).where(ModelTable.model_id == model_id)
    source_ids = list((await db.scalars(
        select(DataSource.id).where(
            DataSource.project_connection_id == connection_id,
            (DataSource.model_id == model_id) | DataSource.id.in_(live_sources),
        )
    )).all())
    if not source_ids and not published_reader:
        return False, []
    model_tables = list((await db.scalars(
        select(ModelTable.physical_name).where(
            ModelTable.model_id == model_id, ModelTable.source_id.in_(source_ids)
        )
    )).all())
    snapshot = await db.scalar(
        select(ModelVersion.snapshot_json).join(
            Model, (Model.deployed_version_id == ModelVersion.id) & (Model.id == ModelVersion.model_id)
        ).where(Model.id == model_id)
    )
    if isinstance(snapshot, dict):
        source_keys = {str(source_id) for source_id in source_ids}
        if deployed_sources:
            # A deployed-only reader keeps its source in the published snapshot.
            source_keys = {
                str(row["id"]) for row in (snapshot.get("data_sources") or ())
                if isinstance(row, dict) and "id" in row
                and str(row.get("project_connection_id")) == str(connection_id)
            }
        model_tables.extend(
            table["physical_name"] for table in (snapshot.get("tables") or ())
            if isinstance(table, dict) and str(table.get("source_id")) in source_keys
            and isinstance(table.get("physical_name"), str)
        )
    model_keys = _registered_table_keys(model_tables, connector, default_project)
    # Accept the exact registered spelling as well as the connector's SQL
    # spelling for an unquoted event name.
    event_names = {
        raw if raw in model_keys else sql for raw, sql in zip(registered_event_keys, sql_event_keys)
    }
    model_matches = published_reader or bool(event_names & model_keys)
    by_family = []
    for family, kind, scope, run, run_owner, artifact_owner in _artifact_scope(model_id):
        running = select(run.id).where(
            run_owner == artifact_owner, run.status == "running",
            kind.source_update_build["run_id"].as_string() == run.id.cast(String),
        ).exists()
        rows = await db.execute(
            select(
                kind.id, kind.built_from_source_tables, kind.built_from_source_connection_id,
                kind.source_update_build, running,
            )
            .where(scope, active_artifact(kind))
        )
        ids = []
        for artifact_id, previous, previous_connection_id, build, build_running in rows:
            if previous_connection_id is not None and previous_connection_id != connection_id:
                previous = []
            building_here = build_running and build.get("connection_id") in (None, str(connection_id))
            current = build["tables"] if building_here else []
            if any(
                model_matches if footprint is None
                else event_names & _registered_table_keys(footprint, connector, default_project)
                for footprint in (previous, current)
            ):
                ids.append(artifact_id)
        if ids:
            by_family.append((family, kind, ids))
    return model_matches, by_family


async def artifacts_built_from(
    db: AsyncSession, model_id: UUID, table_ids: set,
) -> list[tuple[str, Any, list]]:
    """The model's live artifacts built from these model tables, by family: the footprint
    selection of :func:`footprint_artifacts` for a detected change to the tables' columns
    (schema drift).  A table whose registered name cannot be keyed selects every live
    artifact of the model."""
    rows = (await db.execute(
        select(ModelTable.physical_name, ProjectConnection)
        .join(DataSource, DataSource.id == ModelTable.source_id)
        .join(ProjectConnection, ProjectConnection.id == DataSource.project_connection_id)
        .where(ModelTable.model_id == model_id, ModelTable.id.in_(list(table_ids)))
    )).all()
    by_connection: dict = {}
    for name, connection in rows:
        by_connection.setdefault(connection.id, (connection, []))[1].append(name)
    found: dict = {}
    for connection, names in by_connection.values():
        connector = normalize_connection_type(connection.connection_type) or connection.connection_type
        default_project = (resolve_connection_bq_project(connection) or "") if connector == "bigquery" else ""
        try:
            keys = [physical_table_key(name, connector, default_project=default_project, registered=True)
                    for name in names]
        except (ValueError, sqlglot.errors.SqlglotError):
            by_family = [
                (family, kind, list((await db.scalars(select(kind.id).where(scope, active_artifact(kind)))).all()))
                for family, kind, scope, *_ in _artifact_scope(model_id)
            ]
        else:
            _, by_family = await footprint_artifacts(
                db, model_id, connection.id, connector, default_project, keys, keys,
            )
        for family, kind, ids in by_family:
            found.setdefault((family, kind), set()).update(ids)
    return [(family, kind, sorted(ids, key=str)) for (family, kind), ids in found.items() if ids]


async def mark_source_update(db: AsyncSession, kind: Any, ids: list, epoch: int, now: Any) -> None:
    """Record a pending rebuild request at ``epoch`` on these artifacts: they stop serving
    their stored rows, a build that started earlier cannot publish, and the scheduler
    rebuilds them."""
    if kind is AggregateDefinition:
        state = {"is_stale": True}
        previously_servable = (
            (
                ((kind.status == "fresh") & (func.coalesce(kind.invalid_reason, "") == ""))
                | ((kind.status == "pending") & (kind.refresh_prior_status == "fresh"))
            ) & kind.is_stale.is_(False)
        )
    else:
        # While a build runs, keep its lifecycle marker intact. The
        # pending epoch still fences its publication and queues a retry.
        state = {"status": case((kind.status == "invalidating", kind.status), else_="stale")}
        previously_servable = (kind.status == "fresh") | (
            (kind.status == "invalidating")
            & kind.source_update_build["previously_servable"].as_boolean().is_(True)
        )
        state["source_update_previous_manifest"] = case(
            (
                (kind.source_update_epoch.is_(None)) & (kind.status == "fresh"),
                func.jsonb_build_object(
                    "manifest", kind.row_manifest,
                    "run_id", kind.active_refresh_run_id,
                    "refreshed_at", kind.last_refresh_at,
                    "proven_as_of_watermark", kind.proven_as_of_watermark,
                ),
            ),
            else_=kind.source_update_previous_manifest,
        )
    state["source_update_was_servable"] = case(
        (kind.source_update_epoch.is_(None), previously_servable),
        else_=kind.source_update_was_servable,
    )
    await db.execute(
        update(kind).where(kind.id.in_(ids))
        .values(source_update_epoch=epoch, source_invalidated_at=now, source_update_retry_at=None, **state)
    )


async def has_source_update_candidates(db: AsyncSession, model_id: UUID) -> bool:
    """Skip diagnostic routing once all previously serving candidates have rebuilt."""
    pending = [
        select(kind.id).where(
            scope, active_artifact(kind), kind.source_update_epoch.is_not(None),
            kind.source_update_was_servable.is_(True),
        ).exists()
        for _, kind, scope, *_ in _artifact_scope(model_id)[:2]
    ]
    return bool(await db.scalar(select(or_(*pending))))


async def read_source_invalidation(
    db: AsyncSession, model_id: UUID, route: str, artifact_id: str | None,
) -> SourceInvalidation | None:
    """Read evidence for an artifact already admitted by the governed router."""
    if artifact_id is None or route not in {"aggregate", "pocket"}:
        return None
    kind, refreshed = (
        (AggregateDefinition, AggregateDefinition.last_refreshed_at)
        if route == "aggregate" else (PocketDefinition, PocketDefinition.last_refresh_at)
    )
    previous = kind.source_update_previous_manifest if kind is PocketDefinition else null()
    row = (await db.execute(
        select(kind.source_invalidated_at, refreshed, previous).where(
            kind.id == UUID(str(artifact_id)), kind.model_id == model_id,
            kind.source_update_epoch.is_not(None), kind.source_invalidated_at.is_not(None),
            kind.source_update_was_servable.is_(True),
            active_artifact(kind),
        )
    )).one_or_none()
    if row is None:
        return None
    invalidated_at, refreshed_at, previous_generation = row
    return SourceInvalidation(
        invalidated_at, source_update_previous_refresh_time(previous_generation, refreshed_at),
    )
