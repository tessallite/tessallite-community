"""Raw SQL introspection endpoint — preview / member-sampling queries.

model-service uses this to run physical-table queries (table preview,
hierarchy member sampling) through the query-router instead of calling
execute_source_sql directly.  The endpoint does NOT do semantic binding
or aggregate routing — it exists so that all source-database access is
centrally audited and executed by the query-router.
"""
from __future__ import annotations

import logging
import time
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import select

from shared.auth.middleware import (
    CurrentUser,
    enforce_model_scope,
    forbid_service_user,
    require_capability,
)
from shared.auth.roles import PROJECT_MODELER_ROLE
from shared.auth.project_access import load_authorized_model, load_scoped_record
from shared.config.bootstrap import system_snapshot_get
from shared.connection_scope import (
    CrossProjectConnectionError,
    resolve_endpoint_connection,
)
from shared.db.models import DataSource, ProjectConnection, QueryLog
from shared.db.session import get_tenant_db
from shared.error_sanitizer import CLIENT_STATUS, SourceFault, classify_source_error, client_safe_error
from shared.middleware.internal_bypass import INTERNAL_BYPASS_HEADER, is_internal_request_header
from shared.source_executor import (
    USER_QUERY_PURPOSE,
    QueryTimeoutError,
    SourceResultTooLargeError,
    assert_read_only_source_query,
    execute_source_sql,
)
from shared.source_table_probe import (
    SOURCE_TABLE_NOT_FOUND_CODE,
    is_source_table_not_found_error,
)
from src.api.query_failure_log import _source_failure_type

logger = logging.getLogger(__name__)


async def require_modelling_hop(request: Request) -> None:
    """Accept server-built modelling SQL only from a trusted internal hop."""
    marker = request.headers.get(INTERNAL_BYPASS_HEADER, "")
    if not marker.isascii() or not is_internal_request_header(marker):
        raise HTTPException(status_code=403, detail="Internal modelling request required")


router = APIRouter(
    tags=["introspect"],
    dependencies=[Depends(forbid_service_user), Depends(require_modelling_hop)],
)


def _require_read_only(conn_obj, raw_sql: str) -> None:
    """Refuse a statement the source executor would not run as read-only."""
    try:
        assert_read_only_source_query(conn_obj, raw_sql)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc),
        ) from exc


def _client_error_text(exc: BaseException) -> str:
    """The reply text for a failed statement.

    A result-size or timeout refusal is Tessallite's own sentence. Any other
    failure gets the fixed client-safe message for its kind; the driver's
    text, which can name hosts, logins and physical objects, stays in the
    query log.
    """
    if isinstance(exc, (SourceResultTooLargeError, QueryTimeoutError)):
        return str(exc)
    return client_safe_error(exc)


def _failure_type(exc: Exception) -> str:
    """The query-log classification of a failed statement."""
    if isinstance(exc, SourceResultTooLargeError):
        return "result_too_large"
    if isinstance(exc, QueryTimeoutError):
        return "timeout"
    return _source_failure_type(exc)


def _source_failure_status(exc: Exception) -> int:
    """The reply status of a failed statement.

    A cost-cap refusal is the caller's to narrow, and a temporary failure
    (503, 504) may be retried unchanged. Every other source failure is 502.
    """
    fault = classify_source_error(exc)
    code = CLIENT_STATUS[fault]
    if fault is SourceFault.COST_LIMIT or code in {
        status.HTTP_503_SERVICE_UNAVAILABLE, status.HTTP_504_GATEWAY_TIMEOUT,
    }:
        return code
    return status.HTTP_502_BAD_GATEWAY


class IntrospectRequest(BaseModel):
    model_id: str
    raw_sql: str
    source_id: str | None = None


class IntrospectBatchItem(BaseModel):
    key: str
    raw_sql: str


class IntrospectBatchRequest(BaseModel):
    model_id: str
    queries: list[IntrospectBatchItem]
    source_id: str | None = None


class IntrospectResponse(BaseModel):
    columns: list[str]
    rows: list[dict[str, Any]]
    execution_ms: int


class IntrospectBatchResultItem(BaseModel):
    key: str
    columns: list[str]
    rows: list[dict[str, Any]]
    execution_ms: int
    error: str | None = None


class IntrospectBatchResponse(BaseModel):
    results: list[IntrospectBatchResultItem]




def _source_result_limit_kwargs() -> dict[str, int]:
    """The shared query-result row and retained-byte admission limits.

    Offered for every connection; the source executor applies them where its
    connector reads results through them, so no caller decides by type.
    """
    rows = int(system_snapshot_get("result.max_rows"))
    byte_limit = int(system_snapshot_get("result.max_source_bytes"))
    if rows <= 0 or byte_limit <= 0:
        raise ValueError("Source result limits must be positive")
    return {"max_rows": rows, "max_bytes": byte_limit}


async def _resolve_model_connection(
    db, model_id: str, source_id: str | None = None,
    *, expected_project_id=None,
) -> tuple[ProjectConnection | None, str | None]:
    if source_id:
        source = await load_scoped_record(
            db, DataSource, UUID(source_id), model_id=UUID(model_id)
        )
        if source is None:
            return None, "Specified data source not found for this model."
    else:
        source = (
            await db.execute(
                select(DataSource).where(DataSource.model_id == UUID(model_id)).limit(1)
            )
        ).scalar_one_or_none()
        if source is None:
            return None, "No data source configured for this model."
    # Bug-5325: read-time fail-closed defense via the shared resolver (single
    # source of truth shared with the model-service read sites and the
    # normal-query / aggregate-target / pocket-target execution paths). A
    # legacy/imported source row whose project_connection_id points at a
    # connection in a DIFFERENT project must NOT be used to execute
    # introspection against another project's source. expected_project_id is the
    # model's project (from load_authorized_model in the caller).
    if expected_project_id is None:
        # Defensive: callers always pass the model's project_id. Refuse to
        # resolve a connection without a project to validate against rather
        # than fall back to an unchecked lookup.
        return None, "Cannot resolve source connection without model project."
    try:
        conn = await resolve_endpoint_connection(
            db, source, expected_project_id=expected_project_id
        )
    except CrossProjectConnectionError as exc:
        return None, str(exc)
    return conn, None


async def _log_introspect(
    db, model_id: str, user_identity: str,
    raw_sql: str, execution_ms: int, rows_returned: int,
    *,
    actor_account_id: UUID | None = None,
    error_type: str | None = None,
    error_detail: str | None = None,
) -> None:
    """Persist a QueryLog row for an introspection query.

    Bug-5323: accepts optional ``error_type`` / ``error_detail`` so
    failed introspect queries are recorded with ``status='error'``
    instead of the default ``'success'``.
    """
    try:
        log_status = "error" if error_type else "success"
        entry = QueryLog(
            model_id=UUID(model_id),
            user_identity=user_identity,
            actor_identity=user_identity,
            actor_account_id=actor_account_id,
            protocol="introspect",
            raw_query=raw_sql[:4000],
            query_fingerprint="",
            route_type="introspect",
            execution_ms=execution_ms,
            rows_returned=rows_returned,
            bytes_processed=0,
            status=log_status,
            error_type=error_type,
            error_detail=(error_detail or "")[:4000] if error_detail else None,
        )
        db.add(entry)
        await db.commit()
    except Exception:
        await db.rollback()


@router.post("/introspect", response_model=IntrospectResponse)
async def introspect_query(
    body: IntrospectRequest,
    current_user: CurrentUser = Depends(
        require_capability("explore")
    ),
) -> IntrospectResponse:
    """Run one raw read-only statement against the model's source.

    Bug-9896 (audit row A38, decision 4.4c): this is a RAW physical read —
    it applies no persona, no CLS and no RLS, by design. It is therefore a
    MODELLING surface, not a data surface, and is gated at modeller-or-above
    rather than viewer. Embed tokens are refused by the same gate
    (``ensure_project_model_access`` rejects an embed token for any
    above-viewer ``min_role``). Do NOT lower this back to ``viewer``: the
    persona-filtered path for data is the model query, not ``/introspect``.
    """
    enforce_model_scope(current_user, body.model_id)

    async for db in get_tenant_db(current_user.tenant_id):
        model = await load_authorized_model(
            db,
            current_user,
            model_id=body.model_id,
            min_role=PROJECT_MODELER_ROLE,  # Bug-9896: modelling surface, not a data surface
        )
        conn_obj, err = await _resolve_model_connection(
            db, body.model_id, source_id=body.source_id,
            expected_project_id=model.project_id,
        )
        if err or conn_obj is None:
            raise HTTPException(status_code=422, detail=err or "Connection not found")
        _require_read_only(conn_obj, body.raw_sql)

        t0 = time.monotonic()
        try:
            # Generated data-quality scans are internal work; the modeller's
            # own SQL still carries the connection's user-query cost cap.
            rows, columns = await execute_source_sql(
                conn_obj, body.raw_sql, tenant_session=db,
                purpose=USER_QUERY_PURPOSE, read_only=True,
                **_source_result_limit_kwargs(),
            )
        except SourceResultTooLargeError as exc:
            execution_ms = int((time.monotonic() - t0) * 1000)
            await _log_introspect(
                db, body.model_id, current_user.email,
                body.raw_sql, execution_ms, 0,
                actor_account_id=current_user.account_id,
                error_type="result_too_large", error_detail=str(exc),
            )
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except QueryTimeoutError as exc:
            # Bug-5323: log the failure BEFORE raising so the timeout
            # leaves an audit trail in QueryLog.
            execution_ms = int((time.monotonic() - t0) * 1000)
            await _log_introspect(
                db, body.model_id, current_user.email,
                body.raw_sql, execution_ms, 0,
                actor_account_id=current_user.account_id,
                error_type="timeout",
                error_detail=str(exc),
            )
            raise HTTPException(status_code=504, detail=str(exc))
        except Exception as exc:
            # Bug-5323: log execution errors before raising.
            execution_ms = int((time.monotonic() - t0) * 1000)
            if is_source_table_not_found_error(exc):
                await _log_introspect(
                    db, body.model_id, current_user.email,
                    body.raw_sql, execution_ms, 0,
                    actor_account_id=current_user.account_id,
                    error_type=SOURCE_TABLE_NOT_FOUND_CODE,
                    error_detail=str(exc),
                )
                raise HTTPException(
                    status_code=404,
                    detail={
                        "code": SOURCE_TABLE_NOT_FOUND_CODE,
                        "message": "The requested source table was not found.",
                    },
                ) from exc
            await _log_introspect(
                db, body.model_id, current_user.email,
                body.raw_sql, execution_ms, 0,
                actor_account_id=current_user.account_id,
                error_type=_failure_type(exc),
                error_detail=str(exc),
            )
            raise HTTPException(
                status_code=_source_failure_status(exc), detail=_client_error_text(exc),
            ) from exc
        execution_ms = int((time.monotonic() - t0) * 1000)

        await _log_introspect(
            db, body.model_id, current_user.email,
            body.raw_sql, execution_ms, len(rows),
            actor_account_id=current_user.account_id,
        )

        return IntrospectResponse(
            columns=columns, rows=rows, execution_ms=execution_ms,
        )


@router.post("/introspect/batch", response_model=IntrospectBatchResponse)
async def introspect_batch(
    body: IntrospectBatchRequest,
    current_user: CurrentUser = Depends(
        require_capability("explore")
    ),
) -> IntrospectBatchResponse:
    """Run up to 20 raw read-only statements against the model's source.

    Bug-9900 (rule-4 wave 0b): same reasoning as ``/introspect`` under
    Bug-9896 — this is a RAW physical read that applies no persona, no CLS
    and no RLS, so it is a MODELLING surface and is gated at
    modeller-or-above. Embed tokens are refused by the same gate.

    Caller set at the time of the change (all in model-service):
    ``calendar.py::check_calendar_coverage`` (now modeller-gated, Bug-9900),
    ``calendar.py::_calendar_has_year_label`` (only caller ``bind_calendar``,
    already ``require_role("modeler")``), and
    ``hierarchies.py::preview_hierarchy`` (audit row A37). ``preview_hierarchy``
    is still declared ``require_role("viewer")``; under decision 4.4c it is a
    DATA surface that must be re-expressed over the persona model query
    (``/discover/members``) in the later rule-4 wave, at which point it stops
    using this route entirely. Until then it fails CLOSED for a viewer here —
    a viewer-reachable raw physical scan with an RLS predicate spliced in is
    exactly what this gate exists to refuse. The same narrowing reaches XMLA:
    ``gateway/src/router_client.py::get_hierarchy_preview`` forwards the
    CALLER'S JWT, so hierarchy-backed MDSCHEMA member discovery is
    modeller-or-above until Bug-9895 lands. Do NOT lower this back to
    ``viewer``.
    """
    enforce_model_scope(current_user, body.model_id)
    if len(body.queries) > 20:
        raise HTTPException(
            status_code=422,
            detail="Batch introspect limited to 20 queries per request.",
        )

    async for db in get_tenant_db(current_user.tenant_id):
        model = await load_authorized_model(
            db,
            current_user,
            model_id=body.model_id,
            min_role=PROJECT_MODELER_ROLE,  # Bug-9900: modelling surface, not a data surface
        )
        conn_obj, err = await _resolve_model_connection(
            db, body.model_id, source_id=body.source_id,
            expected_project_id=model.project_id,
        )
        if err or conn_obj is None:
            raise HTTPException(status_code=422, detail=err or "Connection not found")
        for item in body.queries:
            _require_read_only(conn_obj, item.raw_sql)

        results: list[IntrospectBatchResultItem] = []
        for item in body.queries:
            t0 = time.monotonic()
            row_count = 0
            error_type: str | None = None
            error_detail: str | None = None
            try:
                rows, columns = await execute_source_sql(
                    conn_obj, item.raw_sql, tenant_session=db,
                    purpose=USER_QUERY_PURPOSE, read_only=True,
                    **_source_result_limit_kwargs(),
                )
                execution_ms = int((time.monotonic() - t0) * 1000)
                row_count = len(rows)
                results.append(IntrospectBatchResultItem(
                    key=item.key,
                    columns=columns,
                    rows=rows,
                    execution_ms=execution_ms,
                ))
            except Exception as exc:
                execution_ms = int((time.monotonic() - t0) * 1000)
                # Bug-5323: classify the error for QueryLog.
                error_type = _failure_type(exc)
                error_detail = str(exc)
                results.append(IntrospectBatchResultItem(
                    key=item.key,
                    columns=[],
                    rows=[],
                    execution_ms=execution_ms,
                    error=_client_error_text(exc),
                ))

            await _log_introspect(
                db, body.model_id, current_user.email,
                item.raw_sql, execution_ms, row_count,
                actor_account_id=current_user.account_id,
                error_type=error_type,
                error_detail=error_detail,
            )

        return IntrospectBatchResponse(results=results)
