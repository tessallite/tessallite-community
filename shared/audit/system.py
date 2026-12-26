"""System-plane audit writer (G-022-01 / F-022-03).

Tenant ``audit_events`` cannot survive tenant-schema drop and cannot record
system-admin actions that have no tenant session. Callers pass the system
DB session and emit **before** ``commit`` so a flush failure rolls back the
mutation.

Pre-migration bootstrap: the login-gated migration path must authenticate before
the system schema exists, so ``system_audit`` skips the event while the audit
table is absent and no migration was ever recorded (probe only: it never touches
the caller's transaction). After that the event is added and flushed before the
caller's commit.

Bug-9552: the probe target is derived from the ``SystemAuditEvent`` ORM table
and is never restated as a literal here. A restated name had drifted to the
tenant table (``audit_events``) while the migration creates
``system_audit_events``. Because ``to_regclass`` returns NULL instead of
raising, the probe reported "absent" on every schema — including fully
migrated ones — so every system audit event was silently discarded.

Bug-9821: the tolerance above is a BOOTSTRAP concession, not a posture. The
tenant plane (``shared.audit.logger.audit_required``) is fail-closed: a
persistence failure raises and the mutation rolls back. This module matches that
posture everywhere except the one window the concession was granted for:

* audit table present            -> normal write; a flush failure propagates.
* absent, nothing recorded in
  ``alembic_version``             -> first-deploy bootstrap. Skip.
* absent, any recorded revision   -> every system revision includes the audit
                                    table, so the store is damaged or foreign.
                                    FAIL CLOSED: raise ``AuditWriteError`` so
                                    the caller's mutation rolls back instead of
                                    committing without durable evidence.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from shared.audit.logger import AuditWriteError
from shared.db.models import SystemAuditEvent
from shared.db.session import SystemSessionLocal

logger = logging.getLogger(__name__)

_AUDIT_TABLE = SystemAuditEvent.__table__
_AUDIT_TABLE_QUALIFIED = f"{_AUDIT_TABLE.schema}.{_AUDIT_TABLE.name}"
_VERSION_TABLE_QUALIFIED = f"{_AUDIT_TABLE.schema}.alembic_version"

# Both lookups in one round trip. ``to_regclass`` returns NULL rather than
# raising for a missing relation, so this probe can never poison the caller's
# transaction.
_PRESENCE_PROBE = (
    "SELECT to_regclass(:audit_table) AS audit_table, "
    "to_regclass(:version_table) AS version_table"
)

_PREPARER = postgresql.dialect().identifier_preparer
_STAMP_QUERY = (
    "SELECT version_num FROM "
    f"{_PREPARER.quote_schema(_AUDIT_TABLE.schema)}."
    f"{_PREPARER.quote('alembic_version')}"
)

# Audit-store states resolved from the schema.
_PRESENT = "present"
_BOOTSTRAP = "bootstrap"
_MISSING_AFTER_MIGRATION = "missing_after_migration"


async def _resolve_audit_store(db: AsyncSession) -> str:
    """Classify the audit store as present, pre-migration, or missing-in-error.

    The probe must never break auditing, so any probe error reports the store
    present (fail closed) and the normal insert path raises as before.
    """
    try:
        result = await db.execute(
            text(_PRESENCE_PROBE),
            {
                "audit_table": _AUDIT_TABLE_QUALIFIED,
                "version_table": _VERSION_TABLE_QUALIFIED,
            },
        )
        row = result.first()
    except Exception:  # noqa: BLE001 — an unreadable probe must not disable auditing
        return _PRESENT
    if row is None:
        return _PRESENT
    audit_table, version_table = row[0], row[1]
    if audit_table is not None:
        return _PRESENT
    if version_table is None:
        # No stamp table at all: nothing has ever been migrated here.
        return _BOOTSTRAP

    try:
        stamps = (await db.execute(text(_STAMP_QUERY))).scalars().all()
    except Exception:  # noqa: BLE001 — an unreadable stamp cannot prove bootstrap
        logger.exception(
            "Could not read %s while classifying a missing audit store.",
            _VERSION_TABLE_QUALIFIED,
        )
        return _MISSING_AFTER_MIGRATION

    # Stamp table present but empty: nothing was applied yet.
    return _MISSING_AFTER_MIGRATION if stamps else _BOOTSTRAP


async def system_audit(
    db: AsyncSession,
    *,
    action: str,
    severity: str,
    actor_email: Optional[str] = None,
    actor_id: Optional[uuid.UUID] = None,
    target_type: Optional[str] = None,
    target_id: Optional[uuid.UUID] = None,
    target_name: Optional[str] = None,
    tenant_slug: Optional[str] = None,
    detail: Optional[dict[str, Any]] = None,
    ip_address: Optional[str] = None,
    required: bool = False,
) -> Optional[SystemAuditEvent]:
    state = await _resolve_audit_store(db)
    if state is _BOOTSTRAP and not required:
        return None  # pre-migration bootstrap: no audit store yet
    if state in (_BOOTSTRAP, _MISSING_AFTER_MIGRATION):
        # Bug-9821: past the bootstrap window the platform plane is fail-closed
        # like the tenant plane. The caller emits before ``commit``, so raising
        # here rolls the mutation back rather than committing it with no
        # durable evidence.
        logger.error(
            "Platform-plane audit store %s is missing for a required write; failing the mutation "
            "closed: action=%s",
            _AUDIT_TABLE_QUALIFIED,
            action,
        )
        raise AuditWriteError(
            f"Required system audit event {action!r} could not be persisted: "
            f"{_AUDIT_TABLE_QUALIFIED} is missing"
        )
    event = SystemAuditEvent(
        timestamp=datetime.now(timezone.utc),
        actor_id=actor_id,
        actor_email=actor_email,
        action=action,
        target_type=target_type,
        target_id=target_id,
        target_name=target_name,
        tenant_slug=tenant_slug,
        severity=severity,
        detail=detail,
        ip_address=ip_address,
    )
    db.add(event)
    await db.flush()
    return event


def _freeze_audit_actor_id(current_user: Any) -> uuid.UUID | None:
    """Return the JWT subject as a UUID when the subject carries one."""
    try:
        return uuid.UUID(str(current_user.user_id))
    except (AttributeError, TypeError, ValueError):
        return None


async def persist_emergency_freeze_audit(
    *,
    current_user: Any,
    service: str,
    operation: str,
    prior_frozen: bool,
    result_frozen: bool,
) -> tuple[bool, str | None]:
    """Persist a deployment-wide freeze transition in the system plane.

    The scheduler control is process-wide, so its audit must not depend on a
    tenant session. Reuse the existing ``tess_system.system_audit_events``
    table and commit before reporting the event as durable. A failed audit
    leaves the emergency state transition in place, but is returned and logged
    as an explicit operational failure.
    """
    try:
        event = SystemAuditEvent(
            timestamp=datetime.now(timezone.utc),
            actor_id=_freeze_audit_actor_id(current_user),
            actor_email=current_user.email,
            action=f"{service}.{operation}",
            target_type="scheduler",
            target_name=service,
            severity="warn",
            detail={
                "actor": str(current_user.user_id),
                "service": service,
                "prior": "frozen" if prior_frozen else "running",
                "result": "frozen" if result_frozen else "running",
            },
        )
        async with SystemSessionLocal() as sys_db:
            sys_db.add(event)
            await sys_db.flush()
            await sys_db.commit()
        return True, None
    except Exception:  # noqa: BLE001 - emergency transition remains fail-open
        logger.exception(
            "%s.%s completed with system audit failure (audit_persisted=false)",
            service,
            operation,
        )
        return False, "system_audit_unavailable"
