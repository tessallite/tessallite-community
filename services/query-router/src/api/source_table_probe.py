"""A scoped physical-table existence check for calendar and drift workflows."""
from __future__ import annotations

import time
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from shared.auth.middleware import (
    CurrentUser, enforce_model_scope, require_capability_or_service_scope,
)
from shared.auth.project_access import load_authorized_model
from shared.auth.roles import PROJECT_MODELER_ROLE
from shared.auth.service_principal import SCOPE_SOURCE_TABLE_PROBE
from shared.db.session import get_tenant_db
from shared.schemas.connection_type import normalize_connection_type
from shared.source_executor import USER_QUERY_PURPOSE, execute_source_sql
from shared.source_table_probe import (
    SOURCE_TABLE_NOT_FOUND_CODE, build_source_table_probe_sql,
    is_source_table_not_found_error,
)
from shared.error_sanitizer import client_safe_error
from src.api.introspect import (
    _failure_type, _log_introspect, _resolve_model_connection, _source_result_limit_kwargs,
)

router = APIRouter(tags=["introspect"])


class SourceTableProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_id: UUID
    source_id: UUID
    qualified_name: str


class SourceTableProbeResponse(BaseModel):
    exists: bool


@router.post("/internal/source-table-exists", response_model=SourceTableProbeResponse)
async def source_table_exists(
    body: SourceTableProbeRequest,
    current_user: CurrentUser = Depends(
        require_capability_or_service_scope("explore", SCOPE_SOURCE_TABLE_PROBE)
    ),
) -> SourceTableProbeResponse:
    """Execute only the fixed probe on a source owned by the requested model."""
    enforce_model_scope(current_user, str(body.model_id))
    async for db in get_tenant_db(current_user.tenant_id):
        model = await load_authorized_model(
            db, current_user, model_id=body.model_id,
            min_role=PROJECT_MODELER_ROLE, service_scope_verified=True,
        )
        connection, error = await _resolve_model_connection(
            db, str(body.model_id), source_id=str(body.source_id),
            expected_project_id=model.project_id,
        )
        if error or connection is None:
            raise HTTPException(status_code=422, detail=error or "Connection not found")
        connector = normalize_connection_type(str(connection.connection_type or ""))
        if not connector:
            raise HTTPException(status_code=422, detail="Source connector is not configured")
        try:
            sql = build_source_table_probe_sql(connector, body.qualified_name)
        except Exception as exc:
            raise HTTPException(status_code=422, detail="Invalid source table name") from exc

        started = time.monotonic()
        try:
            await execute_source_sql(
                connection, sql, tenant_session=db, purpose=USER_QUERY_PURPOSE,
                **_source_result_limit_kwargs(),
            )
        except Exception as exc:
            missing = is_source_table_not_found_error(exc)
            await _log_introspect(
                db, str(body.model_id), current_user.email, sql,
                int((time.monotonic() - started) * 1000), 0,
                actor_account_id=current_user.account_id,
                error_type=SOURCE_TABLE_NOT_FOUND_CODE if missing else _failure_type(exc),
                error_detail=str(exc),
            )
            if missing:
                raise HTTPException(status_code=404, detail={
                    "code": SOURCE_TABLE_NOT_FOUND_CODE,
                    "message": "The requested source table was not found.",
                }) from exc
            # Anything short of a confirmed absence leaves existence unknown.
            raise HTTPException(status_code=502, detail=client_safe_error(exc)) from exc

        await _log_introspect(
            db, str(body.model_id), current_user.email, sql,
            int((time.monotonic() - started) * 1000), 0,
            actor_account_id=current_user.account_id,
        )
        return SourceTableProbeResponse(exists=True)
    raise HTTPException(status_code=500, detail="DB session exhausted")
