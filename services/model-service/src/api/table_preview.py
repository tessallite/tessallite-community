"""
Table Preview and profiling of registered tables, routed through the query-router.

All source-database access goes via the query-router's introspection
endpoints for centralised audit, execution, and connection management.
A registered table is read at the relation governed queries read: its stored
physical name as written, on its own source connection.
"""
from __future__ import annotations

import datetime
import decimal
import logging
from typing import Any
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from src.auth.forwarding import forward_token as _extract_bearer
from shared.auth.project_access import load_scoped_record
from shared.auth.roles import PROJECT_MODELER_ROLE
from shared.config.settings import get_settings
from shared.connector_qualify import registered_relation_sql, transpile_preview_sql
from shared.db.models import DataSource, Model, ModelTable
from shared.db.session import get_tenant_db
from shared.middleware.internal_bypass import internal_request_headers
from shared.schemas.connection_type import normalize_connection_type
from shared.db.transaction_release import release_task_sessions
from src.api._validator_unavailable import router_refusal_text
from src.api._scope import ensure_model_in_project, resolve_source_connection
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role

logger = logging.getLogger(__name__)

_settings = get_settings()

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/tables",
    tags=["table-preview"],
)

PAGE_SIZE_MAX = 200

# Bug-9896: minimum project role for the raw source-table preview.
PREVIEW_MIN_ROLE = PROJECT_MODELER_ROLE


class RegisteredTableProfileRequest(BaseModel):
    table_ids: list[UUID] = Field(min_length=1)


class TablePreviewResponse(BaseModel):
    columns: list[str]
    rows: list[dict[str, Any]]
    page: int
    page_size: int
    has_more: bool
    total_rows: int | None = None


# The largest whole number a browser's JSON parser reads exactly (2^53 - 1).
_JSON_SAFE_INTEGER = 9_007_199_254_740_991


def _serialize_value(v: Any) -> Any:
    """A preview cell as JSON that the browser reads digit for digit.

    Exact decimals and whole numbers outside the browser's safe integer range
    are sent as text, so a key or an amount is never rounded on screen.
    """
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return v if -_JSON_SAFE_INTEGER <= v <= _JSON_SAFE_INTEGER else str(v)
    if isinstance(v, float):
        return v
    if isinstance(v, str):
        return v
    if isinstance(v, decimal.Decimal):
        return str(v)
    if isinstance(v, (datetime.datetime, datetime.date, datetime.time)):
        return v.isoformat()
    return str(v)


async def _resolve_table_context(
    db, table_id: UUID, *, expected_project_id: UUID
):
    stmt = (
        select(ModelTable)
        .join(Model, ModelTable.model_id == Model.id)
        .where(ModelTable.id == table_id, Model.project_id == expected_project_id)
    )
    table = await db.scalar(stmt)
    if table is None:
        return None, None, None, "Table not found."

    return await _resolve_table_source(db, table, expected_project_id=expected_project_id)


async def _resolve_table_source(db, table: ModelTable, *, expected_project_id: UUID):
    """Resolve the source of a table already scoped by the caller."""
    source = await load_scoped_record(
        db, DataSource, table.source_id, model_id=table.model_id
    )
    if source is None:
        return None, None, None, "No data source configured for this table."

    # Bug-5325: fail closed when the source's connection belongs to a different
    # project (legacy/imported malformed row) instead of previewing data from
    # the wrong project's source. resolve_source_connection raises on mismatch.
    conn = await resolve_source_connection(
        db, source, expected_project_id=expected_project_id
    )

    connector = normalize_connection_type((conn.connection_type or "").lower())

    # Governed SQL reads the stored physical_name as written; no source
    # default schema or dataset is applied here either.
    return connector, source, table.physical_name, None


async def _introspect_via_router(
    model_id: str,
    sql: str,
    bearer: str,
    timeout_s: float = 60.0,
    *, source_id: str | None = None,
) -> tuple[list[dict], list[str]]:
    url = f"{_settings.QUERY_ROUTER_URL}/api/v1/introspect"
    # Bug-13236: the router waits on the source; end this task's read-only
    # metadata transactions first so they hold no locks meanwhile.
    await release_task_sessions()
    headers = {"Authorization": f"Bearer {bearer}", **internal_request_headers()}
    body = {"model_id": model_id, "raw_sql": sql}
    if source_id is not None:
        body["source_id"] = source_id
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        resp = await client.post(url, json=body, headers=headers)
        if resp.status_code >= 400:
            detail = router_refusal_text(resp)
            raise HTTPException(status_code=resp.status_code, detail=detail)
        data = resp.json()
        return data["rows"], data["columns"]


@router.get(
    "/{table_id}/preview",
    response_model=TablePreviewResponse,
    # Bug-9896 (audit row A38, decision 4.4c): the table preview is a raw
    # ``SELECT *`` on the PHYSICAL source table — no persona, no CLS, no RLS.
    # It is a MODELLING surface, so it is gated at modeller-or-above rather
    # than viewer. The persona-filtered path for data is the model query.
    # ``forbid_embed_user`` stays: an embed token is never a modeller.
    dependencies=[require_role(PREVIEW_MIN_ROLE)],
)
async def preview_table(
    request: Request,
    project_id: UUID,
    model_id: UUID,
    table_id: UUID,
    page: int = Query(default=0, ge=0),
    page_size: int = Query(default=50, ge=1, le=PAGE_SIZE_MAX),
    count: bool = Query(default=False),
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> TablePreviewResponse:
    bearer = _extract_bearer(request)

    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        table = await load_scoped_record(db, ModelTable, table_id, model_id=model_id)
        if table is None:
            raise HTTPException(status_code=404, detail="Table not found")

        connector, source, physical_name, err = await _resolve_table_source(
            db, table, expected_project_id=project_id
        )
        if err:
            raise HTTPException(status_code=422, detail=err)

        # Render the registered relation in canonical PostgreSQL, then
        # transpile to the connector dialect via sqlglot (single canonical
        # -> dialect path; BigQuery backticks come out of the transpile step).
        try:
            pg_quoted = registered_relation_sql(physical_name)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        source_id = str(source.id)
        offset = page * page_size
        canonical = f"SELECT * FROM {pg_quoted} LIMIT {page_size + 1} OFFSET {offset}"
        sql = transpile_preview_sql(connector, canonical)

        try:
            rows, col_names = await _introspect_via_router(
                str(model_id), sql, bearer, source_id=source_id,
            )
            has_more = len(rows) > page_size
            data_rows = rows[:page_size]

            total_rows: int | None = None
            if count:
                count_canonical = f"SELECT COUNT(*) AS cnt FROM {pg_quoted}"
                count_sql = transpile_preview_sql(connector, count_canonical)
                count_rows, _count_cols = await _introspect_via_router(
                    str(model_id), count_sql, bearer, source_id=source_id,
                )
                total_rows = count_rows[0]["cnt"] if count_rows else 0
        except HTTPException:
            raise
        except Exception as exc:
            # A transport or response fault between the services; the reply
            # never carries internal addresses or exception text.
            logger.warning("Table preview failed for table %s: %s", table_id, exc, exc_info=True)
            if isinstance(exc, httpx.TransportError):
                raise HTTPException(
                    status_code=503, detail="The table preview could not be completed. Try again shortly.",
                ) from exc
            raise HTTPException(
                status_code=502, detail="The table preview could not be completed.",
            ) from exc

        serialized = [
            {col: _serialize_value(row.get(col)) for col in col_names}
            for row in data_rows
        ]

        return TablePreviewResponse(
            columns=col_names,
            rows=serialized,
            page=page,
            page_size=page_size,
            has_more=has_more,
            total_rows=total_rows,
        )


@router.post(
    "/profile",
    # Same bar as profiling a connection: a source cardinality probe.
    dependencies=[require_role(PROJECT_MODELER_ROLE)],
)
async def profile_registered_tables(
    request: Request,
    project_id: UUID,
    model_id: UUID,
    body: RegisteredTableProfileRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[dict]:
    """Profile and classify registered tables by id.

    The query router profiles each table at the relation governed queries
    read, on the table's own source connection. Each entry carries its
    ``model_table_id`` so callers match results by identity, never by name.
    """
    from src.api.connections import (
        _connection_introspect_via_router,
        classify_profiles,
        enforce_profile_batch_limit,
    )

    enforce_profile_batch_limit(len(body.table_ids))
    bearer = _extract_bearer(request)
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
    raw_profiles = await _connection_introspect_via_router(
        "profile",
        {
            "project_id": str(project_id),
            "model_id": str(model_id),
            "model_table_ids": [str(table_id) for table_id in body.table_ids],
        },
        bearer,
        timeout_s=120.0,
    )
    return classify_profiles(raw_profiles)
