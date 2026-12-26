"""
DataSource CRUD routes (physical table/view registrations).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import delete, or_, select

from src.api._source_types import reconcile_imported_dates
from shared.aggregate_connection import (
    deployed_model_ids_reading_source,
    model_ids_reading_source,
)
from shared.auth.project_access import load_scoped_record
from shared.artifact_target_binding import invalidate_artifacts_for_model
from shared.audit.logger import audit_required
from shared.db.models import DataSource, DownstreamAsset, Model, ProjectConnection
from shared.db.session import get_tenant_db
from shared.model_snapshot.import_contracts import IMPORT_PLACEHOLDER, SUSPENDED_TIME_DIMENSIONS
from shared.schemas.connection_type import normalize_connection_type
from shared.schemas.pydantic_models import DataSourceCreate, DataSourceResponse, DataSourceUpdate
from src.api._scope import ensure_model_in_project, referenced_outside_model, resolve_source_connection
from src.api._model_lock import acquire_model_definition_lock
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role
from src.licensing_guard import enforce_demo_source_locked

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/sources", tags=["sources"]
)


async def _measure_source_connection(
    db, project_id: UUID, project_connection_id: UUID | None, request: Request | None
) -> None:
    """Constitution 4.17: adding a source to a model measures its connection."""
    from shared.source_executor import connection_credentials_missing
    from src.api.connections import _measure_behaviour

    conn = (
        await load_scoped_record(
            db, ProjectConnection, project_connection_id, project_id=project_id
        )
        if project_connection_id
        else None
    )
    if request is not None and conn is not None and not connection_credentials_missing(conn):
        await _measure_behaviour(db, conn, request)


async def _validate_source_connection(
    db, project_id: UUID, project_connection_id: UUID
) -> ProjectConnection:
    conn = await load_scoped_record(
        db, ProjectConnection, project_connection_id, project_id=project_id
    )
    if conn is None:
        raise HTTPException(
            status_code=422,
            detail="project_connection_id does not reference an existing connection",
        )
    return conn


def _source_response(source: DataSource, connection_type: str | None) -> DataSourceResponse:
    """The connector type shown is the connection's, never a second stored copy."""
    response = DataSourceResponse.model_validate(source)
    if connection_type:
        response.source_type = normalize_connection_type(connection_type)
    return response


async def _deployed_models_reading_source(
    db, *, project_id: UUID, source_id: UUID
) -> list[dict]:
    """Deployed models of this project whose deployed snapshot reads the source.

    The deployed snapshot, not the editable draft tables, decides which live
    answers change at once. Reports are the downstream assets recorded on each
    affected model.
    """
    model_ids = await deployed_model_ids_reading_source(
        source_id, db, project_id=project_id,
    )
    if not model_ids:
        return []
    models = (
        await db.execute(
            select(Model.id, Model.display_name)
            .where(Model.id.in_(model_ids), Model.deployed_version_id.is_not(None))
            .order_by(Model.display_name, Model.id)
        )
    ).all()
    if not models:
        return []
    reports: dict[UUID, list[dict]] = {}
    rows = (
        await db.execute(
            select(DownstreamAsset.model_id, DownstreamAsset.asset_type, DownstreamAsset.asset_name)
            .where(DownstreamAsset.model_id.in_([m.id for m in models]))
            .order_by(DownstreamAsset.asset_name, DownstreamAsset.id)
        )
    ).all()
    for row in rows:
        reports.setdefault(row.model_id, []).append(
            {"asset_type": row.asset_type, "asset_name": row.asset_name}
        )
    return [
        {"model_id": str(m.id), "display_name": m.display_name, "reports": reports.get(m.id, [])}
        for m in models
    ]


def _repoint_confirmation_token(
    *, project_id: UUID, model_id: UUID, source_id: UUID,
    current_connection_id: UUID, updates: dict, affected: list[dict],
) -> str:
    """Bind confirmation to this operation and the impact list it showed."""
    payload = {
        "project_id": str(project_id),
        "model_id": str(model_id),
        "source_id": str(source_id),
        "from_connection_id": str(current_connection_id),
        "updates": updates,
        "deployed_models": affected,
    }
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@router.post(
    "",
    response_model=DataSourceResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_source(
    project_id: UUID,
    model_id: UUID,
    body: DataSourceCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
    request: Request = None,
) -> DataSourceResponse:
    await enforce_demo_source_locked(current_user.tenant_id)
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-8441: ``data_sources`` IS revert-owned. On the revert path the
        # rehydrator upserts every column of each snapshot source AND
        # hard-deletes every live source absent from the snapshot
        # (``_reconcile_sources_and_targets``, Bug-7147). A source created here
        # without the lock, committing just before that reconcile read, is
        # deleted outright with no error and no audit trail.
        await acquire_model_definition_lock(db, model_id)
        conn = await _validate_source_connection(db, project_id, body.project_connection_id)
        source = DataSource(
            model_id=model_id,
            source_type=normalize_connection_type(conn.connection_type),
            **body.model_dump(),
        )
        db.add(source)
        await db.commit()
        await db.refresh(source)
        response = _source_response(source, conn.connection_type)
        await _measure_source_connection(db, project_id, body.project_connection_id, request)
        return response


@router.get("", response_model=list[DataSourceResponse], dependencies=[require_role("viewer")])
async def list_sources(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[DataSourceResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        result = await db.execute(
            select(DataSource, ProjectConnection.connection_type)
            .join(ProjectConnection, DataSource.project_connection_id == ProjectConnection.id)
            .where(DataSource.model_id == model_id)
        )
        return [_source_response(s, connection_type) for s, connection_type in result.all()]


@router.get("/{source_id}", response_model=DataSourceResponse, dependencies=[require_role("viewer")])
async def get_source(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> DataSourceResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        s = await load_scoped_record(db, DataSource, source_id, model_id=model_id)
        if s is None:
            raise HTTPException(status_code=404, detail="DataSource not found")
        conn = await db.get(ProjectConnection, s.project_connection_id)
        return _source_response(s, conn.connection_type if conn else None)


@router.patch(
    "/{source_id}",
    response_model=DataSourceResponse,
    dependencies=[require_role("modeler")],
)
async def update_source(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    body: DataSourceUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
    request: Request = None,
) -> DataSourceResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-8441: read-modify-write on a revert-owned row. The revert UPSERTS
        # every column of this source from the snapshot, so an edit applied to a
        # pre-revert copy of the row is silently overwritten (or overwrites the
        # restored value). READ-UNDER-LOCK: acquire before the entity fetch so
        # the row this handler edits cannot be replaced underneath it.
        await acquire_model_definition_lock(db, model_id)
        s = await load_scoped_record(db, DataSource, source_id, model_id=model_id)
        if s is None:
            raise HTTPException(status_code=404, detail="DataSource not found")
        updates = body.model_dump(
            exclude_unset=True,
            exclude={"confirm_repoint", "confirm_repoint_token"},
        )
        if any(
            field in updates and updates[field] != getattr(s, field)
            for field in ("project_connection_id", "default_schema", "config")
        ):
            await enforce_demo_source_locked(current_user.tenant_id)
        new_conn_id = updates.get("project_connection_id")
        new_conn = None
        affected: list[dict] = []
        if new_conn_id is not None and new_conn_id != s.project_connection_id:
            new_conn = await _validate_source_connection(db, project_id, new_conn_id)
            # Constitution 1.15: a re-point is a live connection operation. The
            # deployed models reading this source answer from the new
            # connection as soon as it commits, so the modeller confirms after
            # seeing them and their reports.
            affected = await _deployed_models_reading_source(
                db, project_id=project_id, source_id=source_id
            )
            if affected:
                confirmation_token = _repoint_confirmation_token(
                    project_id=project_id,
                    model_id=model_id,
                    source_id=source_id,
                    current_connection_id=s.project_connection_id,
                    updates=updates,
                    affected=affected,
                )
                confirmed = (
                    body.confirm_repoint
                    and body.confirm_repoint_token is not None
                    and body.confirm_repoint_token.isascii()
                    and hmac.compare_digest(
                        body.confirm_repoint_token, confirmation_token,
                    )
                )
                if not confirmed:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "SOURCE_REPOINT_CONFIRMATION_REQUIRED",
                            "message": (
                                "Re-pointing this source changes the live answers of "
                                "deployed models and their reports at once. Confirm "
                                "to continue."
                            ),
                            "deployed_models": affected,
                            "confirmation_token": confirmation_token,
                        },
                    )
        imported = s.source_type == IMPORT_PLACEHOLDER
        # A project import can give an imported source its connector type. Its
        # suspended date roles still come back on a connection that has them.
        if imported or SUSPENDED_TIME_DIMENSIONS in (s.config or {}):
            await reconcile_imported_dates(db, s, new_conn, updates)
        _conn_before = s.project_connection_id
        for k, v in updates.items():
            setattr(s, k, v)
        if new_conn is not None and not imported:
            s.source_type = normalize_connection_type(new_conn.connection_type)
        # Bug-8602: re-pointing a source at another connection changes WHICH
        # physical database every already-built aggregate and pocket of this
        # model was materialised FROM, without touching either ProjectConnection
        # row. A connection-keyed invalidator therefore cannot see it, and the
        # definition closure only refuses the next REBUILD — the artifact
        # already in the serving pool keeps answering from the previous
        # database while the source-route fallback for the same query reads the
        # new one. Invalidate in THIS transaction so the two can never be
        # observed apart.
        if _conn_before != s.project_connection_id:
            # Round-2 review finding 3: also cover any OTHER model whose tables
            # read through this DataSource. Normally none, but ModelTable has no
            # composite FK back to (model_id, source_id), so the state is
            # representable and the reverse enumeration already claims to catch
            # it. A deployed model keeps reading the source after its draft
            # stops, so the deployed readers are covered as well.
            await invalidate_artifacts_for_model(
                db, model_id,
                also_models={
                    *await model_ids_reading_source(source_id, db),
                    *(UUID(m["model_id"]) for m in affected),
                },
                reason=(
                    "The model's source database changed, so this cache was "
                    "built against a different database and must be rebuilt "
                    "before it can serve again."
                ),
            )
            await audit_required(
                db, action="source.repoint", severity="warn",
                actor_email=current_user.email,
                target_type="data_source", target_id=s.id,
                target_name=s.display_name,
                detail={
                    "model_id": str(model_id),
                    "before": {"project_connection_id": str(_conn_before)},
                    "after": {"project_connection_id": str(s.project_connection_id)},
                    "deployed_models": [m["model_id"] for m in affected],
                    "confirmed": bool(affected),
                },
            )
        await db.commit()
        await db.refresh(s)
        conn = new_conn or await db.get(ProjectConnection, s.project_connection_id)
        response = _source_response(s, conn.connection_type if conn else None)
        if new_conn is not None:
            # Constitution 4.17: the model now reads another connection, as if
            # the source were added on it, so that connection is measured.
            await _measure_source_connection(db, project_id, new_conn.id, request)
        return response


@router.delete(
    "/{source_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_source(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    await enforce_demo_source_locked(current_user.tenant_id)
    # Bug-7794 [SECURITY / integrity]: ModelTable.source_id is ondelete=CASCADE,
    # so a bare ``db.delete(source)`` DB-cascades every table (and their
    # columns/UDAs) out from under the model — bypassing the entire Bug-6225
    # table-delete cleanup. That leaves dangling hierarchy levels, half-alive
    # dims/measures in persona allow-lists, un-purged soft references, and no
    # revalidation. Route EVERY table under the source through the same shared
    # cleanup the single-table delete uses, then revalidate once.
    from sqlalchemy.exc import IntegrityError

    from shared.semantic.model_validator import revalidate_model
    from shared.db.models import CalendarTable, ModelTable
    from src.api._table_cleanup import (
        assert_table_not_rls_mapping,
        cleanup_table_dependents,
        is_rls_mapping_integrity_error,
    )
    from src.dependencies.guard import assert_no_declaration_table_references

    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-7982 R6 (round-3 BLOCKER): although the ``data_sources`` row itself is
        # preserved-in-place on revert, this DELETE cascades (FK ondelete=CASCADE +
        # cleanup_table_dependents) to ModelTable/ModelColumn/Dimension/Measure/
        # Hierarchy — the truncate-reinserted snapshot-owned family. It is therefore
        # a read-modify-write that MUST serialise with deploy/revert: without the
        # lock, a concurrent revert reinserts tables/columns while this cascade
        # deletes the pre-revert set, leaving the live model out of sync with the
        # version it was reverted to. Read the table enumeration below under the lock.
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        s = await load_scoped_record(db, DataSource, source_id, model_id=model_id)
        if s is None:
            raise HTTPException(status_code=404, detail="DataSource not found")

        # Lock the source row FOR UPDATE so a concurrent create_table on this
        # source blocks until this delete resolves — otherwise a table created
        # after the enumeration below would miss cleanup and then be
        # cascade-deleted with dangling dependents.
        await db.execute(
            select(DataSource.id)
            .where(DataSource.id == source_id, DataSource.model_id == model_id)
            .with_for_update()
        )

        # Deleting the source cascades to every table that reads it and clears
        # every binding to its calendars, in any model of the tenant.
        if await referenced_outside_model(db, model_id, {ModelTable: or_(
            ModelTable.source_id == source_id,
            ModelTable.calendar_table_id.in_(
                select(CalendarTable.id).where(CalendarTable.data_source_id == source_id)
            ),
        )}):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Cannot delete this source while a table outside this model "
                    "uses it or one of its calendars. Remove that table first."
                ),
            )

        table_ids = (
            await db.execute(
                select(ModelTable.id).where(
                    ModelTable.model_id == model_id,
                    ModelTable.source_id == source_id,
                )
            )
        ).scalars().all()
        # The alias self-FK is tenant-schema-wide rather than composite with
        # model/source. If an out-of-band alias in another source or model
        # points at one of these canonical rows, deleting the source would
        # otherwise reach the FK only after mutating its children and return a
        # raw database error. Same-source aliases are removed below as part of
        # this whole-source operation; foreign dependants refuse generically so
        # their ownership is not disclosed.
        if table_ids:
            external_alias = (
                await db.execute(
                    select(ModelTable.id)
                    .where(
                        ModelTable.alias_of_table_id.in_(table_ids),
                        ModelTable.id.not_in(table_ids),
                    )
                    .limit(1)
                )
            ).scalar()
            if external_alias is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "Cannot delete this source while an explicit alias "
                        "depends on one of its canonical tables. Remove the "
                        "alias first."
                    ),
                )
        await assert_no_declaration_table_references(
            db,
            model_id=model_id,
            table_ids=table_ids,
            operation="delete this source",
        )

        # Reject the whole delete up front if ANY table under the source is an
        # RLS mapping table, so we never partially clean up before a 409 on a
        # later table. (assert_table_not_rls_mapping also locks each table row.)
        for table_id in table_ids:
            await assert_table_not_rls_mapping(
                db, model_id=model_id, table_id=table_id
            )

        for table_id in table_ids:
            await cleanup_table_dependents(db, actor_email=current_user.email, model_id=model_id, table_id=table_id)

        # ``ModelTable.alias_of_table_id`` is RESTRICT so a single canonical
        # delete cannot strand its occurrences. A whole-source delete removes
        # every occurrence in scope, therefore delete aliases first and let the
        # source cascade remove the remaining canonical rows.
        await db.execute(
            delete(ModelTable).where(
                ModelTable.model_id == model_id,
                ModelTable.source_id == source_id,
                ModelTable.alias_of_table_id.is_not(None),
            )
        )
        await db.delete(s)
        try:
            await db.flush()
            # Revalidate once after the whole source (and its cascade) is gone,
            # so the model snapshot reflects the removed tables/measures/dims.
            await revalidate_model(model_id, db, aggregates=False)
            await db.commit()
        except IntegrityError as exc:
            # Safety net: a residual race (an RLS mapping-rule insert that
            # committed past the guard + row lock) must surface as a clean 409,
            # not a raw 500.
            await db.rollback()
            if is_rls_mapping_integrity_error(exc):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "Cannot delete this source; one of its tables is the "
                        "mapping table for a row-security rule. Retire or "
                        "re-point those rules first."
                    ),
                ) from exc
            raise


@router.get(
    "/{source_id}/schemas",
    # Bug-7153: raised from viewer to modeler to match the model-service
    # discover_tables/discover_columns gates and the query-router
    # connection-introspect RBAC (Bug-7167: min_role="modeler").
    dependencies=[require_role("modeler")],
)
async def list_schemas(
    request: Request,
    response: Response,
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[str]:
    """Return every schema/dataset the source connection can see.

    Bug-7153 / Bug-7156: routed through the query-router's governed
    connection-introspection endpoints, never raw SQL from this service.

    Bug-7593 / Bug-10224: the query-router ``discover-schemas`` action reads
    each connector's schema catalogue (``shared.source_schema_discovery``), so
    schemas with no tables are listed. There is no silent fallback: an
    authorization or source failure is reported as such. A list cut at the
    discovery cap carries the response header ``X-Tessallite-Truncated: true``.
    """
    from src.api.connections import _connection_introspect_via_router

    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        source = await load_scoped_record(db, DataSource, source_id, model_id=model_id)
        if source is None:
            raise HTTPException(status_code=404, detail="DataSource not found")
        # Bug-5325: fail closed if this source's connection belongs to another
        # project (legacy/imported malformed row).
        conn = await resolve_source_connection(
            db, source, expected_project_id=project_id
        )
        try:
            payload = await _connection_introspect_via_router(
                "discover-schemas",
                {"connection_id": str(conn.id), "project_id": str(project_id)},
                current_user.raw_token,
            )
        except HTTPException:
            raise
        except Exception as exc:
            # A transport or response fault between the services; the reply
            # never carries internal addresses or exception text.
            logger.warning("Schema list failed for source %s: %s", source_id, exc, exc_info=True)
            raise HTTPException(
                status_code=502, detail="The source schemas could not be listed. Try again shortly.",
            ) from exc
        payload = payload if isinstance(payload, dict) else {}
        if payload.get("truncated") is True:
            response.headers["X-Tessallite-Truncated"] = "true"
        return sorted({
            name for name in payload.get("schemas") or []
            if isinstance(name, str) and name != "__tessallite__"
        })
    return []
