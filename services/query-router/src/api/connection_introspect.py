"""Connection-level introspection — discover/profile routed through the query-router.

Bug-6213: discover_tables, discover_columns, and profile_table were called
directly from the model-service via shared.source_introspection, violating
the gateway-only-data-access invariant.  These endpoints centralise
connection-level introspection through the query-router, matching the
model-scoped ``/introspect`` path that table_preview, calendar, hierarchies,
and data_quality/validator already use.

All three operations accept a ``connection_id`` + ``project_id`` (ownership
guard) and delegate to the existing ``shared.source_introspection`` dispatch
layer, which emits ``[SOURCE_AUDIT]`` lines for every source touch.

Bug-7167: connection-introspection endpoints now enforce project RBAC via
``ensure_project_model_access`` (min_role="modeler") matching the model-service
proxy gate. ``require_capability("explore")`` remains for embed-token gating
but is no longer the sole authorization control.
"""
from __future__ import annotations

import logging
import os
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from shared.auth.middleware import CurrentUser, require_capability
from shared.auth.project_access import (
    ensure_project_model_access,
    load_authorized_model,
    load_scoped_record,
)
from shared.connection_scope import CrossProjectConnectionError, resolve_endpoint_connection
from shared.db.models import DataSource, ModelTable, ProjectConnection
from shared.db.session import get_tenant_db
from shared.error_sanitizer import AuthoredSourceError, client_safe_error

logger = logging.getLogger(__name__)

router = APIRouter(tags=["connection-introspect"])


# ---------------------------------------------------------------------------
# Request / response schemas
# ---------------------------------------------------------------------------

class DiscoverTablesRequest(BaseModel):
    connection_id: str
    project_id: str
    schema_filter: str | None = None
    table_filter: str | None = None


class DiscoverColumnsRequest(BaseModel):
    connection_id: str
    project_id: str
    schema_name: str = Field(alias="schema")
    table: str

    model_config = {"populate_by_name": True}


class DiscoverModelTableColumnsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: UUID
    model_id: UUID
    model_table_id: UUID
    include_metadata: bool = False


class _ProfileTableRef(BaseModel):
    schema_: str | None = Field("public", alias="schema")
    table: str = Field(min_length=1)
    model_config = {"populate_by_name": True}


class ProfileRequest(BaseModel):
    connection_id: str
    project_id: str
    tables: list[_ProfileTableRef] = Field(default_factory=list)


class ProfileModelTablesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: UUID
    model_id: UUID
    model_table_ids: list[UUID] = Field(min_length=1)


class TestStoredConnectionRequest(BaseModel):
    connection_id: str
    project_id: str


class TestDraftConnectionRequest(BaseModel):
    project_id: str
    connection_type: str
    credentials: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)


class ProfileTableResult(BaseModel):
    schema_name: str = Field(alias="schema")
    table: str
    columns: list[dict[str, Any]]
    row_count: int

    model_config = {"populate_by_name": True}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _resolve_connection(
    db, connection_id: str, project_id: str,
    current_user: CurrentUser,
    *,
    min_role: str = "modeler",
) -> ProjectConnection:
    """Look up a ProjectConnection and verify ownership + caller RBAC.

    Fail-closed: if the connection does not exist or belongs to a different
    project the request is rejected (Bug-5325 precedent).

    Bug-7167: the caller's project-level role is now verified via
    ``ensure_project_model_access`` (min_role="modeler"), matching the
    model-service proxy gates on ``discover_tables``, ``discover_columns``,
    and ``profile_tables``. Previously only ``require_capability("explore")``
    was checked, which is a no-op for regular (non-embed) users, allowing
    any authenticated tenant user to introspect any connection.

    Bug-7592 [SECURITY — existence oracle]: every rejection path returns an
    IDENTICAL 404 ``Connection not found`` — whether the connection is absent,
    belongs to a different project, or the caller lacks the required project
    role. The previous code answered "absent" with 404 but "exists but you may
    not touch it" with 403, so an unauthorized caller could probe whether any
    given ``connection_id`` existed simply by observing 403-vs-404. Collapsing
    all three to the same status AND body removes that oracle. A legitimate
    authorized caller for the owning project is unaffected and still receives
    the real connection (and its data).
    """
    # Single canonical rejection so absent / cross-project / unauthorized are
    # indistinguishable to the caller.
    not_found = HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Connection not found",
    )

    # A malformed (non-UUID) id cannot correspond to any connection; treat it
    # as not-found too rather than leaking a distinguishable 500/400.
    try:
        conn_uuid = UUID(connection_id)
        project_uuid = UUID(project_id)
    except (ValueError, AttributeError, TypeError):
        raise not_found

    conn = await load_scoped_record(
        db, ProjectConnection, conn_uuid, project_id=project_uuid
    )
    if conn is None:
        raise not_found
    # Enforce that the calling user has at least modeler role on the project
    # that owns this connection. This closes the RBAC gap where any
    # authenticated tenant user could enumerate/profile any connection
    # by supplying a matching (connection_id, project_id) pair. Bug-7592: an
    # authorization denial collapses to the same 404 as an absent connection
    # so it cannot be used to confirm the connection exists. Non-authorization
    # errors (e.g. a 5xx) are re-raised unchanged.
    try:
        await ensure_project_model_access(
            db, current_user,
            project_id=conn.project_id,
            min_role=min_role,
        )
    except HTTPException as exc:
        if exc.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_404_NOT_FOUND,
        ):
            raise not_found from exc
        raise
    return conn


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.post("/introspect/connection/discover-tables")
async def discover_tables_via_connection(
    body: DiscoverTablesRequest,
    current_user: CurrentUser = Depends(require_capability("explore")),
) -> dict:
    """Return tables from the source database identified by *connection_id*.

    Response: ``{"tables": [{"schema", "table", "type"}], "truncated": bool}``.
    """
    from shared.source_introspection import (
        discover_tables as _discover,
        normalize_discover_payload,
    )

    async for db in get_tenant_db(current_user.tenant_id):
        conn = await _resolve_connection(db, body.connection_id, body.project_id, current_user)
        try:
            raw = await _discover(
                conn, schema=body.schema_filter, table_filter=body.table_filter, tenant_session=db,
            )
            return normalize_discover_payload(raw)
        except AuthoredSourceError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            logger.error(
                "discover_tables failed for connection %s: %s",
                body.connection_id, exc, exc_info=True,
            )
            raise HTTPException(
                status_code=502,
                detail=client_safe_error(exc),
            )
    return {"tables": [], "truncated": False}


@router.post("/introspect/connection/discover-schemas")
async def discover_schemas_via_connection(
    body: DiscoverTablesRequest,
    current_user: CurrentUser = Depends(require_capability("explore")),
) -> dict:
    """Return every schema/dataset the connection can see, including empty
    ones (Bug-10224).

    Response: ``{"schemas": [str], "truncated": bool}``.
    """
    from shared.source_schema_discovery import discover_schemas as _discover

    async for db in get_tenant_db(current_user.tenant_id):
        conn = await _resolve_connection(db, body.connection_id, body.project_id, current_user)
        try:
            return await _discover(conn, tenant_session=db)
        except AuthoredSourceError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            logger.error(
                "discover_schemas failed for connection %s: %s",
                body.connection_id, exc, exc_info=True,
            )
            raise HTTPException(
                status_code=502,
                detail=client_safe_error(exc),
            )
    return {"schemas": [], "truncated": False}


@router.post("/introspect/connection/discover-columns")
async def discover_columns_via_connection(
    body: DiscoverColumnsRequest | DiscoverModelTableColumnsRequest,
    current_user: CurrentUser = Depends(require_capability("explore")),
) -> list[dict]:
    """Return source columns for a project connection or a registered model table.

    Response: ``[{"column_name": str, "data_type": str, "is_nullable": bool}]``.
    """
    from shared.source_introspection import discover_columns, discover_registered_table_columns

    async for db in get_tenant_db(current_user.tenant_id):
        if isinstance(body, DiscoverModelTableColumnsRequest):
            conn, physical_name = await _resolve_model_table_for_discovery(db, body, current_user)
        else:
            conn = await _resolve_connection(db, body.connection_id, body.project_id, current_user)
        try:
            if isinstance(body, DiscoverModelTableColumnsRequest):
                return await discover_registered_table_columns(
                    conn, physical_name, tenant_session=db, with_primary_keys=body.include_metadata,
                )
            return await discover_columns(
                conn, schema=body.schema_name, table=body.table, tenant_session=db,
            )
        except AuthoredSourceError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            logger.error(
                "discover_columns failed for connection %s: %s",
                conn.id, exc, exc_info=True,
            )
            raise HTTPException(
                status_code=502,
                detail=client_safe_error(exc),
            )
    return []


async def _resolve_model_table_for_discovery(db, body: DiscoverModelTableColumnsRequest, current_user: CurrentUser):
    """Resolve the exact table and source registered in the authorized draft model."""
    model = await load_authorized_model(
        db, current_user, project_id=body.project_id, model_id=body.model_id, min_role="modeler",
    )
    table, conn = await _registered_model_table(db, model, body.model_table_id)
    return conn, table.physical_name


async def _registered_model_table(db, model, model_table_id: UUID):
    """A table registered in *model*, with its own source connection."""
    row = (await db.execute(
        select(ModelTable, DataSource)
        .join(DataSource, ModelTable.source_id == DataSource.id)
        .where(ModelTable.id == model_table_id, ModelTable.model_id == model.id,
               DataSource.model_id == model.id)
    )).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Model table not found")
    table, source = row
    try:
        conn = await resolve_endpoint_connection(db, source, expected_project_id=model.project_id)
    except CrossProjectConnectionError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return table, conn


@router.post("/introspect/connection/profile")
async def profile_tables_via_connection(
    body: ProfileRequest | ProfileModelTablesRequest,
    current_user: CurrentUser = Depends(require_capability("explore")),
) -> list[dict]:
    """Profile tables on a project connection, or registered model tables.

    Returns raw column metadata and row counts; the model-service applies
    classification / role-suggestion logic on top. A registered model table is
    profiled at the relation governed queries read, on its own source
    connection, and its entry carries ``model_table_id``.

    Response: ``[{"schema": str | null, "table": str, "columns": [...], "row_count": int | null}]``.
    A null count means the source could not supply a reliable value.
    """
    from shared.connector_qualify import registered_relation
    from shared.source_introspection import is_truncation_profile_ref, profile_table

    registered = isinstance(body, ProfileModelTablesRequest)
    requested = body.model_table_ids if registered else body.tables
    if not requested:
        return []

    if not registered:
        for tbl in body.tables:
            schema = tbl.schema_ or "public"
            if is_truncation_profile_ref(schema, tbl.table):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Truncation markers are not real tables and cannot be profiled.",
                )

    # Bug-7157: enforce the same table-count cap at the query-router level
    # that the model-service proxy applies, so direct callers cannot bypass
    # the batch-size guard. The model-service cap (PROFILE_MAX_TABLES, default
    # 25) is the canonical limit; read independently so this boundary is
    # self-contained.
    try:
        max_tables = int(os.getenv("PROFILE_MAX_TABLES", "25"))
    except (TypeError, ValueError):
        max_tables = 25
    if max_tables > 0 and len(requested) > max_tables:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Profile request exceeds the maximum of {max_tables} tables "
                f"per call ({len(requested)} requested). Split the request "
                f"into smaller batches."
            ),
        )

    async for db in get_tenant_db(current_user.tenant_id):
        if registered:
            model = await load_authorized_model(
                db, current_user, project_id=body.project_id, model_id=body.model_id, min_role="modeler",
            )
            targets = [
                await _registered_model_table(db, model, table_id)
                for table_id in dict.fromkeys(body.model_table_ids)
            ]
            log_ref = f"model {body.model_id}"
        else:
            conn = await _resolve_connection(db, body.connection_id, body.project_id, current_user)
            log_ref = f"connection {body.connection_id}"
        results: list[dict] = []
        try:
            if registered:
                for table, conn in targets:
                    relation = registered_relation(table.physical_name)
                    columns, row_count = await profile_table(
                        conn, catalog=relation.catalog or None, schema=relation.db or None,
                        table=relation.name, tenant_session=db,
                    )
                    results.append({
                        "model_table_id": str(table.id),
                        "schema": ".".join(part.name for part in relation.parts[:-1]) or None,
                        "table": relation.name,
                        "columns": columns,
                        "row_count": row_count,
                    })
            else:
                for tbl in body.tables:
                    schema = tbl.schema_ or "public"
                    columns, row_count = await profile_table(
                        conn, schema=schema, table=tbl.table, tenant_session=db,
                    )
                    results.append({
                        "schema": schema,
                        "table": tbl.table,
                        "columns": columns,
                        "row_count": row_count,
                    })
        except AuthoredSourceError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            logger.error("profile failed for %s: %s", log_ref, exc, exc_info=True)
            raise HTTPException(
                status_code=502,
                detail=client_safe_error(exc),
            )
        return results
    return []


@router.post("/introspect/connection/test")
async def test_stored_connection(
    body: TestStoredConnectionRequest,
    current_user: CurrentUser = Depends(require_capability("explore")),
) -> dict:
    """Test stored credentials through the query-router.

    Model-service must not open the customer's source from ``/test``.
    Admin on the owning project — same bar as model-service ``require_role("admin")``.
    """
    from shared.source_introspection import test_connection as _shared_test

    async for db in get_tenant_db(current_user.tenant_id):
        conn = await _resolve_connection(
            db, body.connection_id, body.project_id, current_user,
            min_role="admin",
        )
        try:
            ok, detail = await _shared_test(conn, tenant_session=db)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            logger.error(
                "test_connection failed for connection %s: %s",
                body.connection_id, exc, exc_info=True,
            )
            raise HTTPException(
                status_code=502,
                detail=client_safe_error(exc),
            )
        if ok:
            return {"ok": True}
        return {"ok": False, "detail": detail}
    return {"ok": False, "detail": "No tenant session"}


@router.post("/introspect/connection/behaviour")
async def measure_connection_behaviour(
    body: TestStoredConnectionRequest,
    current_user: CurrentUser = Depends(require_capability("explore")),
) -> dict:
    """Run the behaviour probes on a stored connection (constitution 4.17).

    Literal values only: no table is read. The caller (model service) stores
    the returned profile on the connection. Modeler on the owning project, the
    bar for adding a source to a model, which measures its connection.
    """
    from shared.connection_behaviour import measure_profile, warnings_for
    from src.rewrite.dialects import render_behaviour_probe

    async for db in get_tenant_db(current_user.tenant_id):
        conn = await _resolve_connection(
            db, body.connection_id, body.project_id, current_user,
            min_role="modeler",
        )
        try:
            profile = await measure_profile(
                conn, tenant_session=db, render_probe=render_behaviour_probe,
            )
        except Exception as exc:
            logger.error(
                "measure_behaviour failed for connection %s: %s",
                body.connection_id, exc, exc_info=True,
            )
            raise HTTPException(status_code=502, detail=client_safe_error(exc)) from exc
        return {"profile": profile, "warnings": warnings_for(profile["results"])}
    raise HTTPException(status_code=503, detail="No tenant session")


@router.post("/introspect/connection/test-draft")
async def test_draft_connection(
    body: TestDraftConnectionRequest,
    current_user: CurrentUser = Depends(require_capability("explore")),
) -> dict:
    """Test unsaved / merged credentials through the query-router."""
    from shared.source_introspection import test_connection_raw

    try:
        project_uuid = UUID(body.project_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid project_id")

    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_project_model_access(
            db, current_user,
            project_id=project_uuid,
            min_role="admin",
        )
        try:
            ok, detail = await test_connection_raw(
                body.connection_type, body.credentials, body.config or {},
                tenant_session=db,
                project_id=project_uuid,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            logger.error(
                "test_connection_raw failed for draft on project %s: %s",
                body.project_id, exc, exc_info=True,
            )
            raise HTTPException(
                status_code=502,
                detail=client_safe_error(exc),
            )
        if ok:
            return {"ok": True}
        return {"ok": False, "detail": detail}
    return {"ok": False, "detail": "No tenant session"}
