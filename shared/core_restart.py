"""Durable Core restart marker and per-owner recovery accounting.

The model-service owns the initial write. Every service start reconciles the
work that service owns and reports it to the marker when one is pending. The
last marker is kept in the existing system settings table; the audit event
preserves the incident history.

Recovery closes only work whose owning process has ended. Each process holds
its presence (``shared.process_presence``) before it admits work and records
its identity on the work it starts or claims; ``abandoned_owners`` proves an
owner ended. Peers keep running beside a starting process, so it reconciles
an ended process's work at every start without waiting for the others.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Awaitable, Callable, Iterable

from sqlalchemy import select, text

from shared import process_presence
from shared.db.models import SystemAuditEvent, SystemSetting, SystemTenant
from shared.db.session import SystemSessionLocal

logger = logging.getLogger(__name__)

KEY = "core.last_restart"
REASON = "The service restarted while this work was in progress"


async def record_child_exit(service: str, exit_code: int, exited_at: datetime) -> str:
    """Called by the model-service entrypoint after the launcher sees a child exit."""
    if exited_at.tzinfo is None:
        raise ValueError("exit time must carry a timezone")
    restart_id = str(uuid.uuid4())
    detail = {
        "id": restart_id,
        "process": service,
        "exit_code": int(exit_code),
        "exited_at": exited_at.astimezone(timezone.utc).isoformat(),
        "cleaned": {},
        "alert_pending": True,
    }
    async with SystemSessionLocal() as db:
        async with db.begin():
            setting = await db.get(SystemSetting, KEY, with_for_update=True)
            if setting is None:
                db.add(SystemSetting(key=KEY, value_json=detail))
            else:
                setting.value_json = detail
            db.add(SystemAuditEvent(
                timestamp=exited_at,
                action="core.unexpected_child_exit",
                target_type="core_restart",
                target_id=uuid.UUID(restart_id),
                severity="error",
                detail={"process": service, "exit_code": int(exit_code)},
            ))
    return restart_id


async def last_restart() -> dict | None:
    async with SystemSessionLocal() as db:
        setting = await db.get(SystemSetting, KEY)
        return dict(setting.value_json) if setting is not None else None


async def active_tenant_slugs() -> list[str]:
    async with SystemSessionLocal() as db:
        return list((await db.execute(
            select(SystemTenant.slug).where(
                SystemTenant.is_active.is_(True),
                SystemTenant.deletion_started_at.is_(None),
            )
        )).scalars().all())


async def report_cleanup(restart_id: str, owner: str, counts: dict[str, int]) -> None:
    """Merge an owner's idempotent result without erasing another owner."""
    async with SystemSessionLocal() as db:
        async with db.begin():
            setting = await db.get(SystemSetting, KEY, with_for_update=True)
            if setting is None or setting.value_json.get("id") != restart_id:
                return
            detail = dict(setting.value_json)
            cleaned = dict(detail.get("cleaned") or {})
            if owner in cleaned:
                return
            cleaned[owner] = {key: int(value) for key, value in counts.items()}
            detail["cleaned"] = cleaned
            setting.value_json = detail
            db.add(SystemAuditEvent(
                timestamp=datetime.now(timezone.utc),
                action="core.restart_cleanup",
                target_type="core_restart",
                target_id=uuid.UUID(restart_id),
                severity="info",
                detail={"owner": owner, "counts": cleaned[owner]},
            ))


def recovery_cutoff(exited_at: datetime | None) -> datetime:
    """Running work an owner created before this instant is treated as interrupted.

    The cutoff is the recovery time, not the recorded exit: peers keep admitting
    work after the exit is recorded and until they stop.
    """
    now = datetime.now(timezone.utc)
    return now if exited_at is None else max(now, exited_at)


async def abandoned_owners(owner_ids: Iterable[uuid.UUID | None]) -> set[uuid.UUID]:
    """The recorded process identities whose process has ended.

    A presence lock that can be taken has no living holder, and an identity
    is never reused, so the answer stays true after this transaction ends
    the probe locks. The probe is shared so that concurrent recoveries do
    not mistake each other for the owner. Unknown (None) owners are never
    returned.
    """
    candidates = sorted({owner for owner in owner_ids if owner is not None})
    if not candidates:
        return set()
    abandoned: set[uuid.UUID] = set()
    async with SystemSessionLocal() as db:
        async with db.begin():
            for owner in candidates:
                if await db.scalar(text("SELECT pg_try_advisory_xact_lock_shared(:key)"),
                                   {"key": process_presence.presence_key(owner)}):
                    abandoned.add(owner)
    return abandoned


async def recover_owner(
    owner: str,
    cleanup: Callable[[datetime | None], Awaitable[dict[str, int]]],
) -> None:
    """Reconcile the work ended processes left, at every start of the owner.

    The process first takes its own presence, so nothing it admits later can
    be mistaken for abandoned work. Work a previous process left running is
    closed whether or not that process ended in a recorded Core exit: a stop
    signal, a killed container or a one-container-per-service installation
    writes no marker. ``cleanup`` closes only work whose owner has ended
    (``abandoned_owners`` or an existing per-run lock), so it runs beside
    live peers. It receives the recorded exit time when this start follows a
    Core exit the owner has not yet reported, otherwise None; its counts are
    merged into that incident, or only logged when there is none to report to.
    """
    await process_presence.hold()
    record = await last_restart()
    pending = record is not None and owner not in (record.get("cleaned") or {})
    exited_at = datetime.fromisoformat(record["exited_at"]) if pending else None
    counts = await cleanup(exited_at)
    if pending:
        await report_cleanup(record["id"], owner, counts)
    elif any(counts.values()):
        logger.warning("Startup recovery for %s: %s", owner, counts)
