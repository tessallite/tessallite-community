"""
Query log and miss log read routes.
"""
from __future__ import annotations

import csv
import io
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import false, func, or_, select

from shared.db.models import Model, QueryLog, QueryMissLog, RouteLog
from shared.hit_rate import (
    COMPOSITE_ROUTE_TYPE,
    composite_acceleration,
    line_acceleration,
)
from shared.query_log_client_kinds import ClientKindLiteral
from shared.db.session import get_tenant_db
from shared.fingerprint_saving import DISCOVERY_PROTOCOL as _PROBE_DISCOVERY_PROTOCOL
from shared.schemas.pydantic_models import (
    PaginatedQueryLogResponse,
    QueryLogResponse,
    QueryMissLogResponse,
)
from src.auth.middleware import (
    CurrentUser,
    forbid_embed_user,
    is_human_tenant_admin_or_system_admin,
    require_tenant_admin,
)
from src.auth.rbac import require_role

router = APIRouter(prefix="/projects/{project_id}/logs", tags=["logs"])

# Bug-7451: probe/introspection rows (route_type="introspect") and BI-client
# catalogue member-enumeration queries (protocol="discover_members") are logged
# for auditability but are NOT user queries.  The metrics and analytics
# endpoints already exclude them (F-030-09, Bug-6425); the query-log list and
# CSV export must do the same by default so a modeler sees real user traffic.
# The caller can opt in to probe rows via ``include_probes=true``.
_PROBE_EXCLUDED_ROUTE_TYPES = ("introspect",)

# Bug-7451 / CF-030-DS-F03002: the client_kind literal that FastAPI validates
# must include every value produced by the query-router, gateway, and other
# writers.  "headless", "agent", and "mcp" were added to writers but never to
# the filter type, causing 422 when a user tries to filter by those sources.
# Bug-8070: that recurred (the KPI bridge shipped with no origin at all), so the
# domain now lives in ONE place and this filter derives from it rather than
# restating it.
_CLIENT_KIND_LITERAL = ClientKindLiteral
# Unlabelled is a filter only. It must never become a writable origin.
_CLIENT_FILTER = _CLIENT_KIND_LITERAL | Literal["unlabelled"]


def query_activity_scope(current_user: CurrentUser, actor_column=QueryLog.actor_account_id):
    """Limit user activity to its authenticated actor unless audit access applies."""
    if is_human_tenant_admin_or_system_admin(current_user):
        return True
    return actor_column == current_user.account_id if current_user.account_id is not None else false()


def _apply_query_log_filters(
    stmt,
    *,
    model_id: UUID | None,
    status: str | None,
    error_type: str | None,
    route_type: str | None,
    client_kind: str | None,
    user_identity: str | None,
    date_from: datetime | None,
    date_to: datetime | None,
    include_probes: bool = False,
):
    # Bug-7451: exclude probe traffic by default so the user-facing query log
    # shows only real user queries.  When include_probes=True the rows are
    # retained (a modeler can still inspect them explicitly).
    if not include_probes:
        stmt = stmt.where(
            QueryLog.route_type.notin_(_PROBE_EXCLUDED_ROUTE_TYPES),
            QueryLog.protocol.is_distinct_from(_PROBE_DISCOVERY_PROTOCOL),
        )
    if model_id is not None:
        stmt = stmt.where(QueryLog.model_id == model_id)
    if status is not None and status != "all":
        stmt = stmt.where(QueryLog.status == status)
    if error_type is not None:
        stmt = stmt.where(QueryLog.error_type == error_type)
    if route_type is not None:
        stmt = stmt.where(QueryLog.route_type == route_type)
    if client_kind == "unlabelled":
        stmt = stmt.where(
            QueryLog.client_kind.is_(None),
            QueryLog.protocol.in_(("jdbc", "xmla", "dax", "mdx")),
        )
    elif client_kind is not None:
        stmt = stmt.where(QueryLog.client_kind == client_kind)
    if user_identity is not None:
        escaped = user_identity.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        stmt = stmt.where(or_(
            QueryLog.user_identity.ilike(f"%{escaped}%"),
            QueryLog.display_identity.ilike(f"%{escaped}%"),
        ))
    if date_from is not None:
        stmt = stmt.where(QueryLog.created_at >= date_from)
    if date_to is not None:
        stmt = stmt.where(QueryLog.created_at <= date_to)
    return stmt


@router.get("/queries", response_model=PaginatedQueryLogResponse)
async def list_query_logs(
    project_id: UUID,
    model_id: UUID | None = Query(None),
    status: str | None = Query(None, description="Filter: success, error, or all"),
    error_type: str | None = Query(None, description="Filter by error_type"),
    route_type: str | None = Query(None, description="Filter: source, aggregate, pocket"),
    client_kind: _CLIENT_FILTER | None = Query(
        None, description="Filter by client kind",
    ),
    user_identity: str | None = Query(None, description="Partial match on user identity"),
    date_from: datetime | None = Query(None, description="Start of date range (ISO 8601)"),
    date_to: datetime | None = Query(None, description="End of date range (ISO 8601)"),
    include_probes: bool = Query(
        False,
        description=(
            "Bug-7451: include introspect/discover-members probe traffic. "
            "Default false — the log shows only real user queries."
        ),
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("viewer"),
) -> PaginatedQueryLogResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model_ids_q = select(Model.id).where(Model.project_id == project_id)
        offset = (page - 1) * page_size
        base = QueryLog.model_id.in_(model_ids_q) & query_activity_scope(current_user)
        full_access = is_human_tenant_admin_or_system_admin(current_user)
        stmt = (
            select(QueryLog)
            .where(base)
            .order_by(QueryLog.created_at.desc(), QueryLog.id.desc())
            .offset(offset)
            .limit(page_size)
        )
        count_stmt = select(func.count()).where(base)

        filter_kw = dict(
            model_id=model_id, status=status, error_type=error_type,
            route_type=route_type, client_kind=client_kind, user_identity=user_identity,
            date_from=date_from, date_to=date_to, include_probes=include_probes,
        )
        stmt = _apply_query_log_filters(stmt, **filter_kw)
        count_stmt = _apply_query_log_filters(count_stmt, **filter_kw)

        result = await db.execute(stmt)
        logs = [QueryLogResponse.model_validate(r) for r in result.scalars().all()]
        await _fill_acceleration(db, logs)
        if not full_access:
            for log in logs:
                log.rewritten_query = None
                log.security_rules_applied = None
                log.error_detail = None
                log.aggregate_id = None
                log.pocket_id = None

        count_result = await db.execute(count_stmt)
        total = count_result.scalar_one()

        return PaginatedQueryLogResponse(items=logs, total=total, page=page, page_size=page_size)


async def _fill_acceleration(db, logs: list[QueryLogResponse]) -> None:
    """Set each line's served outcome; a composite line's comes from its
    operand lines (shared/hit_rate.py)."""
    composite_ids = [log.id for log in logs if log.route_type == COMPOSITE_ROUTE_TYPE]
    operand_outcomes: dict = {}
    if composite_ids:
        rows = await db.execute(
            select(QueryLog.parent_log_id, QueryLog.route_type, QueryLog.cache_status)
            .where(QueryLog.parent_log_id.in_(composite_ids))
        )
        for parent_id, route_type, cache_status in rows.all():
            operand_outcomes.setdefault(parent_id, []).append(
                line_acceleration(route_type, cache_status)
            )
    for log in logs:
        if log.status != "success":
            continue
        if log.route_type == COMPOSITE_ROUTE_TYPE:
            log.acceleration = composite_acceleration(operand_outcomes.get(log.id, []))
        else:
            log.acceleration = line_acceleration(log.route_type, log.cache_status)


_CSV_COLUMNS = [
    "created_at", "user_identity", "actor_identity", "protocol", "client_kind", "raw_query", "route_type",
    "status", "error_type", "execution_ms", "rows_returned", "query_fingerprint", "display_identity",
]

# F-030-13: columns whose values are attacker-controllable free text and must
# be guarded against spreadsheet formula injection before export.
_CSV_TEXT_COLUMNS = frozenset({"user_identity", "actor_identity", "display_identity", "raw_query", "error_type"})

# Leading characters that Excel / LibreOffice / Google Sheets interpret as the
# start of a formula. A value beginning with any of these is neutralised by
# prefixing a single quote so it is treated as literal text.
_CSV_INJECTION_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value: object) -> object:
    """Neutralise CSV/spreadsheet formula injection in free-text fields (F-030-13).

    A query author who can place ``=HYPERLINK(...)`` (or ``+``/``-``/``@``) at the
    start of their SQL or identity would otherwise have it execute when an admin
    opens the export in a spreadsheet. Prefixing a single quote forces literal text.
    """
    if not isinstance(value, str) or value == "":
        return value
    if value[0] in _CSV_INJECTION_PREFIXES:
        return "'" + value
    return value


_MAX_EXPORT_ROWS = 50_000


@router.get("/queries/export")
async def export_query_logs_csv(
    project_id: UUID,
    model_id: UUID | None = Query(None),
    status: str | None = Query(None),
    error_type: str | None = Query(None),
    route_type: str | None = Query(None),
    client_kind: _CLIENT_FILTER | None = Query(None),
    user_identity: str | None = Query(None),
    date_from: datetime | None = Query(None),
    date_to: datetime | None = Query(None),
    include_probes: bool = Query(
        False,
        description="Bug-7451: include probe traffic in the CSV export.",
    ),
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> StreamingResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model_ids_q = select(Model.id).where(Model.project_id == project_id)
        stmt = (
            select(QueryLog)
            .where(QueryLog.model_id.in_(model_ids_q))
            .order_by(QueryLog.created_at.desc(), QueryLog.id.desc())
            .limit(_MAX_EXPORT_ROWS + 1)
        )
        stmt = _apply_query_log_filters(
            stmt, model_id=model_id, status=status, error_type=error_type,
            route_type=route_type, client_kind=client_kind, user_identity=user_identity,
            date_from=date_from, date_to=date_to, include_probes=include_probes,
        )
        result = await db.execute(stmt)
        rows = result.scalars().all()

        buf = io.StringIO()
        buf.write("\ufeff")  # Without this mark Excel misreads accented text.
        writer = csv.writer(buf)
        writer.writerow(_CSV_COLUMNS)
        truncated = len(rows) > _MAX_EXPORT_ROWS
        for r in rows[:_MAX_EXPORT_ROWS]:
            writer.writerow([
                _csv_safe(getattr(r, col, "")) if col in _CSV_TEXT_COLUMNS
                else getattr(r, col, "")
                for col in _CSV_COLUMNS
            ])

        if truncated:
            writer.writerow([f"NOTE: export truncated to the most recent {_MAX_EXPORT_ROWS} queries. Narrow the date range."])
        buf.seek(0)
        return StreamingResponse(
            buf,
            media_type="text/csv",
            headers={
                "Content-Disposition": "attachment; filename=query_log_export.csv",
                "X-Tessallite-Export-Truncated": "true" if truncated else "false",
                "X-Tessallite-Export-Row-Cap": str(_MAX_EXPORT_ROWS),
            },
        )


class RouteTraceStage(BaseModel):
    route_stage: str
    detail: dict


@router.get("/queries/{query_log_id}/trace", response_model=list[RouteTraceStage])
async def get_query_trace(
    project_id: UUID,
    query_log_id: UUID,
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> list[RouteTraceStage]:
    """Return the stored parse/bind/route trace for one logged query.

    RouteLog rows were write-only — three stages were written per query and read
    by nothing, so the post-hoc trace support needs was unreachable without raw
    DB access. This exposes them, scoped to the caller's project (the QueryLog
    must belong to a model in ``project_id``), ordered parse -> bind -> route.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        # A row without a model has no provable project ownership.
        log_id = await db.scalar(
            select(QueryLog.id).where(
                QueryLog.id == query_log_id,
                QueryLog.model_id.in_(select(Model.id).where(Model.project_id == project_id)),
            )
        )
        if log_id is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Query log not found")

        _STAGE_ORDER = {"parse": 0, "bind": 1, "route": 2}
        rows = (
            await db.execute(
                select(RouteLog).where(RouteLog.query_log_id == query_log_id)
            )
        ).scalars().all()
        ordered = sorted(rows, key=lambda r: _STAGE_ORDER.get(r.route_stage, 99))
        return [
            RouteTraceStage(route_stage=r.route_stage, detail={
                key: value for key, value in (r.detail or {}).items() if key not in {"principal", "caller"}
            })
            for r in ordered
        ]


@router.get("/misses", response_model=list[QueryMissLogResponse])
async def list_miss_logs(
    project_id: UUID,
    model_id: UUID | None = Query(None),
    # F-030-24: the miss table already carries a persona and an occurrence
    # count, but neither was filterable — a modeler triaging recurring misses
    # could not isolate a persona's misses or drop one-off noise.
    persona_id: UUID | None = Query(None),
    min_occurrence: int = Query(1, ge=1),
    limit: int = Query(100, ge=1, le=1000),
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> list[QueryMissLogResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        model_ids_q = select(Model.id).where(Model.project_id == project_id)
        stmt = select(QueryMissLog).order_by(QueryMissLog.last_seen_at.desc())
        if model_id is not None:
            stmt = stmt.where(
                QueryMissLog.model_id == model_id,
                QueryMissLog.model_id.in_(model_ids_q),
            )
        else:
            stmt = stmt.where(QueryMissLog.model_id.in_(model_ids_q))
        if persona_id is not None:
            stmt = stmt.where(QueryMissLog.persona_id == persona_id)
        if min_occurrence > 1:
            stmt = stmt.where(QueryMissLog.occurrence_count >= min_occurrence)
        stmt = stmt.limit(limit)
        result = await db.execute(stmt)
        return [QueryMissLogResponse.model_validate(r) for r in result.scalars().all()]
