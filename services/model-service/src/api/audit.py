"""Audit log API — list, filter, CSV export.

GET  /admin/audit-events           — paginated, filterable
GET  /admin/audit-events/export    — CSV download

System events have a separate reader requiring a human system administrator.
"""
from __future__ import annotations

import csv
import io
from contextlib import aclosing
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select

from shared.auth.identity import canonical_email
from shared.db.models import AuditEvent, SystemAuditEvent
from shared.db.session import get_system_db, get_tenant_db
from shared.schemas.pydantic_models import (
    AuditEventListResponse,
    AuditEventResponse,
)
from src.auth.middleware import CurrentUser, require_system_admin, require_tenant_admin

router = APIRouter(prefix="/admin", tags=["audit"])

# F-022-09: CSV exports are capped for safety. The cap is surfaced to the
# caller via the ``X-Tessallite-Export-Truncated`` response header and a final
# CSV notice row, so a compliance admin is never silently handed a partial set.
_EXPORT_ROW_CAP = 10000

# Bug-6314: audit fields (actor_email, action, target_name, detail) contain
# attacker-influenced text. A spreadsheet app treats a cell that begins with a
# formula trigger as a live formula (CSV/formula injection), so a crafted
# target name like ``=cmd|...`` executes when a compliance admin opens the
# export. Neutralise any cell that starts with a trigger or a control byte by
# prefixing a single quote — the OWASP-recommended mitigation that keeps the
# value readable as text.
_CSV_FORMULA_TRIGGERS = ("=", "+", "-", "@", "\t", "\r", "\n")


def _csv_safe(value) -> str:
    """Return a CSV-injection-safe string for ``value``."""
    if value is None:
        return ""
    s = value if isinstance(value, str) else str(value)
    if s and s[0] in _CSV_FORMULA_TRIGGERS:
        return "'" + s
    return s


def _build_query(
    event=AuditEvent,
    *,
    actor_email: Optional[str] = None,
    action: Optional[str] = None,
    target_type: Optional[str] = None,
    severity: Optional[str] = None,
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
):
    stmt = select(event)
    if actor_email:
        stmt = stmt.where(
            func.lower(event.actor_email) == canonical_email(actor_email)
        )
    if action:
        stmt = stmt.where(event.action == action)
    if target_type:
        stmt = stmt.where(event.target_type == target_type)
    if severity:
        stmt = stmt.where(event.severity == severity)
    if from_date:
        stmt = stmt.where(event.timestamp >= from_date)
    if to_date:
        stmt = stmt.where(event.timestamp <= to_date)
    return stmt


def _register_reader(prefix: str, *, system: bool):
    # Bind storage and authority together at registration, never from request filters.
    routes = APIRouter(prefix=prefix)
    event = SystemAuditEvent if system else AuditEvent
    authorize = require_system_admin if system else require_tenant_admin

    def sessions(user):
        return get_system_db() if system else get_tenant_db(user.tenant_id)

    @routes.get("", response_model=AuditEventListResponse)
    async def list_audit_events(
        current_user: CurrentUser = Depends(authorize),
        actor_email: Optional[str] = Query(None),
        action: Optional[str] = Query(None),
        target_type: Optional[str] = Query(None),
        severity: Optional[str] = Query(None),
        from_date: Optional[datetime] = Query(None),
        to_date: Optional[datetime] = Query(None),
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> AuditEventListResponse:
        async with aclosing(sessions(current_user)) as stream:
            db = await anext(stream)
            base = _build_query(
                event,
                actor_email=actor_email,
                action=action,
                target_type=target_type,
                severity=severity,
                from_date=from_date,
                to_date=to_date,
            )
            count_result = await db.execute(
                select(func.count()).select_from(base.subquery())
            )
            total = count_result.scalar() or 0

            rows_result = await db.execute(
                base.order_by(event.timestamp.desc(), event.id.desc())
                .limit(limit)
                .offset(offset)
            )
            items = [
                AuditEventResponse.model_validate(r) for r in rows_result.scalars().all()
            ]
            return AuditEventListResponse(
                items=items, total=total, limit=limit, offset=offset
            )


    @routes.get("/actions")
    async def list_audit_actions(
        current_user: CurrentUser = Depends(authorize),
    ) -> list[str]:
        """Distinct action names for the audit filter picker."""
        async with aclosing(sessions(current_user)) as stream:
            db = await anext(stream)
            rows = await db.execute(
                select(event.action).distinct().order_by(event.action)
            )
            return [a for a in rows.scalars().all() if a]


    @routes.get("/export")
    async def export_audit_events(
        current_user: CurrentUser = Depends(authorize),
        actor_email: Optional[str] = Query(None),
        action: Optional[str] = Query(None),
        target_type: Optional[str] = Query(None),
        severity: Optional[str] = Query(None),
        from_date: Optional[datetime] = Query(None),
        to_date: Optional[datetime] = Query(None),
    ) -> StreamingResponse:
        async with aclosing(sessions(current_user)) as stream:
            db = await anext(stream)
            base = _build_query(
                event,
                actor_email=actor_email,
                action=action,
                target_type=target_type,
                severity=severity,
                from_date=from_date,
                to_date=to_date,
            )
            # Fetch one beyond the cap so we can tell whether the result was
            # truncated and tell the caller, rather than silently returning a
            # partial set (F-022-09). Narrow the range with from_date/to_date to
            # keep an export bounded by the admin's intent, not by the row cap.
            rows_result = await db.execute(
                base.order_by(event.timestamp.desc(), event.id.desc()).limit(_EXPORT_ROW_CAP + 1)
            )
            events = list(rows_result.scalars().all())
            truncated = len(events) > _EXPORT_ROW_CAP
            if truncated:
                events = events[:_EXPORT_ROW_CAP]

            buf = io.StringIO()
            buf.write("\ufeff")  # Without this mark Excel misreads accented text.
            writer = csv.writer(buf)
            writer.writerow([
                "timestamp", "actor_email", "action", "target_type",
                "target_name", "severity", "ip_address", "detail",
                *(["tenant_slug"] if system else []),
            ])
            for e in events:
                writer.writerow([
                    e.timestamp.isoformat() if e.timestamp else "",
                    _csv_safe(e.actor_email),
                    _csv_safe(e.action),
                    _csv_safe(e.target_type),
                    _csv_safe(e.target_name),
                    _csv_safe(e.severity),
                    _csv_safe(e.ip_address),
                    _csv_safe(e.detail) if e.detail else "",
                    *([_csv_safe(e.tenant_slug)] if system else []),
                ])
            if truncated:
                # A trailing notice row makes the truncation visible even to a
                # viewer who opens the CSV without reading the headers.
                writer.writerow([
                    f"NOTE: export truncated to the most recent {_EXPORT_ROW_CAP} "
                    "events. Narrow the date range (from_date/to_date) to export "
                    "the full set for a period.",
                ])

            buf.seek(0)
            headers = {
                "Content-Disposition": "attachment; filename=audit_events.csv",
                "X-Tessallite-Export-Truncated": "true" if truncated else "false",
                "X-Tessallite-Export-Row-Cap": str(_EXPORT_ROW_CAP),
            }
            return StreamingResponse(buf, media_type="text/csv", headers=headers)

    router.include_router(routes)


_register_reader("/audit-events", system=False)
_register_reader("/system-audit-events", system=True)
