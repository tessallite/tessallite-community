"""Bounded readiness probes shared by services that use the system database.

Readiness is deliberately separate from process liveness.  A service may keep
its process alive while PostgreSQL is unavailable so the orchestrator does not
turn a dependency outage into a restart cascade.
"""
from __future__ import annotations

import asyncio

from shared.config.settings import get_settings


async def probe_metadata_database() -> tuple[bool, str]:
    """Run one bounded metadata-database probe and return ``(ready, detail)``.

    Imports for the session and SQL expression stay inside the probe so tests
    and service startup can replace the configured session factory without
    rebinding this shared helper.  The probe performs no migrations, writes, or
    dependency calls.
    """

    from sqlalchemy import text

    from shared.db.session import SystemSessionLocal

    timeout = get_settings().READINESS_PROBE_TIMEOUT_SECONDS
    try:
        async with SystemSessionLocal() as session:
            try:
                await asyncio.wait_for(
                    session.execute(text("SELECT 1")), timeout=timeout
                )
            except asyncio.TimeoutError:
                # A cancelled SQLAlchemy/asyncpg operation can leave its
                # connection in a pending-rollback state. Discard it so a
                # health check cannot poison the system pool used by requests.
                await session.invalidate()
                return False, "metadata database probe timed out"
            except asyncio.CancelledError:
                # Preserve caller cancellation, but finish invalidation before
                # the context returns the connection to the shared pool.
                await asyncio.shield(session.invalidate())
                raise
            except Exception:  # noqa: BLE001 — readiness must never raise
                await session.invalidate()
                return False, "metadata database unavailable"
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — readiness must never raise
        return False, "metadata database unavailable"
    return True, "ok"


async def probe_runtime_database() -> tuple[bool, str]:
    """Bounded probe that the runtime receipt DB is reachable and at this image's head.

    Bug-10050 / EXT-R1 F12: analytical success requires receipt persistence.
    Serving readiness must not report OK when only the metadata DB is up.

    Bug-10511: reachability is not enough. An image must not report ready on a
    runtime schema older (or newer) than its own ``runtime@head``, so the probe
    reads the one-row Alembic ledger ``receipts.alembic_version`` through the
    application-role runtime factory (the runtime baseline grants that role
    SELECT) — no writes. Missing/blank URL, connection
    errors, an unresolvable head or a revision mismatch fail closed.
    """

    async def _probe(head: str) -> str | None:
        from sqlalchemy import text as sa_text

        from shared.db.runtime import get_runtime_session_factory

        factory = await get_runtime_session_factory()
        async with factory() as session:
            rows = list((await session.execute(
                sa_text("SELECT version_num FROM receipts.alembic_version")
            )).scalars().all())
        if rows != [head]:
            return "runtime schema mismatch"
        return None

    timeout = get_settings().READINESS_PROBE_TIMEOUT_SECONDS
    try:
        from shared.db.tenant_readiness import migration_scripts

        # Resolved from the shipped Alembic graph (cached), never a constant.
        head = migration_scripts().get_revision("runtime@head")
        if head is None or not head.revision:
            return False, "runtime migration graph did not resolve runtime@head"
        problem = await asyncio.wait_for(_probe(str(head.revision)), timeout=timeout)
    except asyncio.TimeoutError:
        return False, "runtime database probe timed out"
    except Exception:  # noqa: BLE001 — readiness must never raise
        return False, "runtime database unavailable"
    if problem:
        return False, problem
    return True, "ok"
