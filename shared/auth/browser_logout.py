"""Browser sign-in identity and its durable renewal/revocation state."""
from __future__ import annotations

import re
from contextlib import aclosing
from datetime import datetime, timezone
from hashlib import sha256
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from shared.db.models import BrowserSession, SystemTenant, TenantBrowserSession
from shared.db.session import get_system_db, get_tenant_db, get_tenant_maintenance_db

COOKIE_NAME = "logout_proof"  # retired, cleared during the cutover
COOKIE_PATH = "/api/v1/auth/logout/session"
CSRF_COOKIE = "browser_csrf_token"
# Renewals never change the selector. Use the browser's persistent-cookie limit
# so an older renewal response cannot switch which sign-in the browser presents.
SELECTOR_MAX_AGE_SECONDS = 400 * 24 * 60 * 60
_CSRF_FORMAT = re.compile(r"b1\.[A-Za-z0-9_-]{43}")


def session_id(csrf: str | None) -> UUID | None:
    if csrf and _CSRF_FORMAT.fullmatch(csrf):
        return UUID(bytes=sha256(csrf.encode()).digest()[:16])
    return None


def access_cookie(sid: UUID) -> str:
    return f"browser_access_{sid.hex}"


def token_deadline(exp: int) -> datetime:
    # JWT expiration is evaluated at whole seconds, including the exp second.
    return datetime.fromtimestamp(exp + 1, tz=timezone.utc)


async def begin_session(sid: UUID, payload: dict) -> None:
    tenant = payload["tenant_id"]
    expiry = token_deadline(payload["exp"])
    if tenant != "__system__":
        async with aclosing(get_tenant_db(tenant)) as sessions:
            db = await anext(sessions)
            await db.execute(delete(TenantBrowserSession).where(
                TenantBrowserSession.expires_at <= func.statement_timestamp(),
            ))
            db.add(TenantBrowserSession(id=sid, subject=payload["sub"], expires_at=expiry))
            await db.commit()
        await record_tenant_locator(sid, tenant, expiry)
        return
    async for db in get_system_db():
        await db.execute(delete(BrowserSession).where(
            BrowserSession.expires_at <= func.statement_timestamp(),
        ))
        db.add(BrowserSession(
            id=sid, tenant_id=tenant, subject=payload["sub"], expires_at=expiry,
        ))
        await db.commit()


async def record_tenant_locator(sid: UUID, tenant: str, expiry: datetime) -> None:
    """Keep only routing information for sign-out when the browser JWT is gone."""
    async with aclosing(get_system_db()) as sessions:
        db = await anext(sessions)
        statement = insert(BrowserSession).values(
            id=sid, tenant_id=tenant, subject="", expires_at=expiry, tenant_backed=True,
        )
        await db.execute(statement.on_conflict_do_update(
            index_elements=[BrowserSession.id],
            set_={"expires_at": func.greatest(BrowserSession.expires_at, statement.excluded.expires_at)},
            where=(BrowserSession.tenant_id == tenant) & BrowserSession.tenant_backed,
        ))
        await db.execute(delete(BrowserSession).where(
            BrowserSession.expires_at <= func.statement_timestamp(),
        ))
        await db.commit()


async def promote_tenant_session(sid: UUID, tenant: str, *, maintenance: bool = False) -> None:
    """Move a pre-upgrade session on first use, serializing competing transfers."""
    legacy = select(BrowserSession).where(
        BrowserSession.id == sid, BrowserSession.tenant_id == tenant,
        ~BrowserSession.tenant_backed, BrowserSession.expires_at > func.clock_timestamp(),
    )
    async with aclosing(get_system_db()) as system_sessions:
        if await (await anext(system_sessions)).scalar(legacy.with_only_columns(BrowserSession.id)) is None:
            return
    # Resolve the tenant before holding a system connection, including with
    # a single-slot system pool. The committed marker prevents fallback
    # from reviving this session after a tenant-side deletion.
    tenant_db = get_tenant_maintenance_db if maintenance else get_tenant_db
    async with (
        aclosing(tenant_db(tenant)) as tenant_sessions,
        aclosing(get_system_db()) as system_sessions,
    ):
        db = await anext(tenant_sessions)
        system = await anext(system_sessions)
        original = await system.scalar(legacy.with_for_update())
        if original is not None:
            await db.execute(insert(TenantBrowserSession).values(
                id=sid, subject=original.subject, expires_at=original.expires_at,
            ).on_conflict_do_nothing(index_elements=[TenantBrowserSession.id]))
            await db.commit()
            original.tenant_backed = True
            original.subject = ""
            await system.commit()


async def session_is_active(
    sid: UUID, tenant_id: str, subject: str, *,
    tenant_db: AsyncSession | None = None, system_db: AsyncSession | None = None,
) -> bool:
    if tenant_db is not None:
        tenant_query = select(TenantBrowserSession.id).where(
            TenantBrowserSession.id == sid, TenantBrowserSession.subject == subject,
            TenantBrowserSession.expires_at > func.clock_timestamp(),
        )
        if await tenant_db.scalar(tenant_query) is not None:
            return True
    system_query = select(BrowserSession.id).where(
        BrowserSession.id == sid, BrowserSession.tenant_id == tenant_id,
        BrowserSession.subject == subject, BrowserSession.expires_at > func.clock_timestamp(),
        ~BrowserSession.tenant_backed,
    )
    if system_db is not None:
        active = await system_db.scalar(system_query) is not None
    else:
        async with aclosing(get_system_db()) as sessions:
            active = await (await anext(sessions)).scalar(system_query) is not None
    # A concurrent transfer may have committed between the two reads.
    return active or (tenant_db is not None and await tenant_db.scalar(tenant_query) is not None)


async def renew_session(
    db: AsyncSession, sid: UUID, old_exp: int, new_exp: int, *, tenant: bool,
) -> bool:
    # Recheck expiry after obtaining the row lock, including when the
    # preceding revocation transaction rolled back while we waited.
    session = TenantBrowserSession if tenant else BrowserSession
    locked = await db.scalar(select(session.id).where(session.id == sid).with_for_update())
    if locked is None:
        return False
    updated = await db.scalar(
        update(session).where(
            session.id == sid, session.expires_at > func.clock_timestamp(),
            func.clock_timestamp() < token_deadline(min(old_exp, new_exp)),
        ).values(expires_at=func.greatest(session.expires_at, token_deadline(new_exp)))
        .returning(session.id)
    )
    return updated is not None


async def end_session(
    db: AsyncSession, sid: UUID, *, tenant: bool,
) -> BrowserSession | TenantBrowserSession | None:
    session = TenantBrowserSession if tenant else BrowserSession
    return await db.scalar(
        delete(session).where(session.id == sid).returning(session)
    )


async def session_tenant(sid: UUID) -> str | None:
    async with aclosing(get_system_db()) as sessions:
        db = await anext(sessions)
        return await db.scalar(select(BrowserSession.tenant_id).where(BrowserSession.id == sid))


async def retire_tenant_locators(db: AsyncConnection | AsyncSession, tenant_id: str) -> None:
    await db.execute(delete(BrowserSession).where(
        BrowserSession.tenant_id == tenant_id, BrowserSession.tenant_id != "__system__",
    ))


async def retire_deleted_tenant_locator(sid: UUID, tenant_id: str) -> bool:
    """Confirm permanent deletion and remove any remaining browser locator."""
    async with aclosing(get_system_db()) as sessions:
        db = await anext(sessions)
        tenant_exists = select(SystemTenant.id).where(SystemTenant.slug == tenant_id).exists()
        retire_locator = delete(BrowserSession).where(
            BrowserSession.id == sid, BrowserSession.tenant_id == tenant_id, ~tenant_exists,
        ).cte()
        # Use one snapshot even when the deletion transaction already removed the locator.
        deleted = await db.scalar(select(~tenant_exists).add_cte(retire_locator))
        if deleted:
            await db.commit()
        return bool(deleted)
