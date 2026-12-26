"""Close every open session of a disabled tenant (constitution 3.15).

Owner decision, 9 Dec 2026: tenant admission is checked when work starts
(sign-in, token refresh, each new tenant session), and disabling a tenant
closes the tenant's sessions, so no session opened before the disable can
continue, also after the tenant is enabled again. Standing credentials
(Personal Access Tokens, glossary share links, source-update tokens) are not
sessions; each use of them is refused while the tenant is disabled.

The disable records ``SystemTenant.sessions_closing_since``; the tenant cannot
be enabled again until a close has completed and cleared it.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.audit.logger import audit_required
from shared.auth import authority_fence
from shared.auth.embed_revocation import revoke_embed_token
from shared.db.models import EmbedTokenMint, SystemTenant
from shared.db.session import get_tenant_maintenance_db
from src.auth.token_version import bump_tenant_token_versions


async def _still_disabled(db: AsyncSession, tenant_id: str) -> bool:
    """Hold the tenant authority shared and read whether the tenant is disabled.

    Enabling a tenant takes that authority exclusively, so it cannot happen
    between this read and the end of ``db``'s transaction.
    """
    system_db = await authority_fence.acquire_authority_fence(db, tenant_id=tenant_id, exclusive=False)
    active = await system_db.scalar(select(SystemTenant.is_active).where(SystemTenant.slug == tenant_id))
    return active is False


async def close_tenant_sessions(tenant_id: str, *, actor_email: str) -> dict[str, int] | None:
    """End the tenant's account tokens and unexpired embed tokens.

    Embed revocations are recorded first, each through the one revocation
    path and its own authority lock; the token-version bump then holds the
    tenant authority fence until its commit. Safe to repeat.

    Each step that reads or ends sessions first confirms, under that fence,
    that the tenant is still disabled. A close that finishes after the tenant
    was enabled again (possible only once a later disable has closed the same
    sessions) therefore ends nothing issued since; it returns ``None``.
    """
    now = datetime.now(timezone.utc)
    disabled, mints = False, []
    async for db in get_tenant_maintenance_db(tenant_id):
        disabled = await _still_disabled(db, tenant_id)
        if disabled:
            mints = (await db.execute(
                select(EmbedTokenMint.jti, EmbedTokenMint.expires_at).where(
                    EmbedTokenMint.revoked_at.is_(None), EmbedTokenMint.expires_at > now,
                )
            )).all()
    if not disabled:
        return None
    # Every token read above was issued before the disable, so revoking it
    # stays correct even if the tenant is enabled while this runs.
    for jti, expires_at in mints:
        await revoke_embed_token(jti=jti, tenant_id=tenant_id, revoked_by=actor_email, expires_at=expires_at)
    closed = None
    async for db in get_tenant_maintenance_db(tenant_id):
        if await _still_disabled(db, tenant_id):
            accounts = await bump_tenant_token_versions(db)
            if mints:
                await db.execute(
                    update(EmbedTokenMint)
                    .where(EmbedTokenMint.jti.in_([jti for jti, _ in mints]))
                    .values(revoked_at=func.clock_timestamp())
                )
            await audit_required(
                db,
                action="tenant.sessions_closed",
                severity="critical",
                actor_email=actor_email,
                detail={"accounts": accounts, "embed_tokens": len(mints)},
            )
            await db.commit()
            closed = {"accounts": accounts, "embed_tokens": len(mints)}
    return closed
