"""Embed token revocation — in-memory cached blocklist backed by PostgreSQL.

Bug-6306 / Bug-6352: revocation is TENANT-SCOPED, in both the check and the
storage key.

The revoke endpoint takes a bare ``jti`` and the platform keeps no register of
issued embed tokens, so it cannot prove at revoke time that the caller owns the
token being named. A jti is not a secret either — it is plaintext in every
embed JWT, and those end up in ISV pages, referrer headers and access logs. The
authorization decision is therefore made where the owning tenant IS known: a
revocation only silences a token presented by the SAME tenant that recorded it.

Storage is keyed on ``(jti, tenant_id)``, not ``jti``. With one row per jti the
two tenants shared a slot, and both orderings were exploitable:

* stranger writes SECOND, last-writer-wins upsert → the owner's revocation is
  overwritten and the killed token is live again (access-control bypass);
* stranger writes FIRST, plain insert → the owner's own revoke collides on the
  primary key and the token can never be killed (denial of revocation).

Per-tenant rows remove the shared slot, so neither ordering is reachable. See
migration 0189.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from shared.config.settings import get_settings
from shared.db.models import RevokedEmbedToken
from shared.db.session import get_system_db

# Each replica starts empty and retains at most EMBED_REVOCATION_CACHE_MAX_ENTRIES
# positive tenant/token pairs until the next refresh. PostgreSQL decides every
# miss, including overflow and a revoke committed on another replica.
_cache: dict[tuple[str, str], None] = {}
_cache_loaded_at: float = 0.0
_CACHE_TTL_SECONDS = 60
_cache_lock = asyncio.Lock()  # H-05 fix: protect concurrent cache access


def _remember(jti: str, tenant_id: str) -> None:
    if len(_cache) < get_settings().EMBED_REVOCATION_CACHE_MAX_ENTRIES:
        _cache[jti, tenant_id] = None


async def _refresh_cache(*, db=None) -> None:
    """Refresh the cache from database. Caller must hold _cache_lock."""
    global _cache_loaded_at
    if db is None:
        async for session in get_system_db():
            await _refresh_cache(db=session)
        return
    now = datetime.now(timezone.utc)
    result = await db.execute(
        select(RevokedEmbedToken.jti, RevokedEmbedToken.tenant_id).where(
            RevokedEmbedToken.expires_at > now
        ).limit(get_settings().EMBED_REVOCATION_CACHE_MAX_ENTRIES)
    )
    _cache.clear()
    for jti, tenant_id in result.all():
        _remember(str(jti), tenant_id)
    _cache_loaded_at = time.monotonic()


async def _is_revoked_for_tenant_in_db(jti: str, tenant_id: str, *, db=None) -> bool:
    """Authoritative single-row check against the shared revocation table."""
    now = datetime.now(timezone.utc)
    try:
        uuid_jti = UUID(jti)
    except (ValueError, TypeError):
        return False
    if db is None:
        async for session in get_system_db():
            return await _is_revoked_for_tenant_in_db(jti, tenant_id, db=session)
        return False
    row = await db.execute(
        select(RevokedEmbedToken.jti).where(
            RevokedEmbedToken.jti == uuid_jti,
            RevokedEmbedToken.tenant_id == tenant_id,
            RevokedEmbedToken.expires_at > now,
        )
    )
    return row.first() is not None


async def is_embed_token_revoked(jti: str, tenant_id: str, *, db=None) -> bool:
    """Return True if *jti* was revoked BY THE TENANT that owns the token.

    ``tenant_id`` is the tenant claim of the token being validated. A
    revocation recorded by a different tenant is not this tenant's business
    and is ignored (Bug-6306 / Bug-6352).
    """
    # H-05 fix: atomic check-then-refresh to prevent duplicate refreshes.
    # Bug-13116: a caller that brings a session already holds a system
    # connection. It refreshes over that session and never waits for the lock:
    # the lock's holder may itself be waiting for a connection. The
    # authoritative lookup below decides whenever the refresh is skipped.
    if db is None or not _cache_lock.locked():
        async with _cache_lock:
            if time.monotonic() - _cache_loaded_at > _CACHE_TTL_SECONDS:
                await (_refresh_cache() if db is None else _refresh_cache(db=db))
    if (jti, tenant_id) in _cache:
        return True
    # F-021-08: a cache MISS on one replica can be stale — a token revoked on
    # another replica is not in this process's map until the next refresh (up
    # to 60s). Confirm the miss with an authoritative indexed lookup so
    # cross-replica revocation takes effect immediately. The positive case
    # above never reaches the DB; only the comparatively rare "looks valid"
    # case pays one cheap point lookup. Cache the confirmed revocation so
    # subsequent requests short-circuit.
    revoked = (await _is_revoked_for_tenant_in_db(jti, tenant_id, db=db)
               if db is not None else await _is_revoked_for_tenant_in_db(jti, tenant_id))
    if revoked:
        _remember(jti, tenant_id)
    return revoked


async def revoke_embed_token(
    jti: UUID,
    tenant_id: str,
    revoked_by: str,
    expires_at: datetime,
) -> None:
    """Record a revocation for *jti* under *tenant_id*.

    The upsert conflicts on the full ``(jti, tenant_id)`` key, so it only ever
    refreshes THIS tenant's own record — re-revoking is idempotent, and no
    tenant's write can touch another tenant's row.
    """
    from shared.auth.authority_fence import lock_system_authority

    async for db in get_system_db():
        await lock_system_authority(db, tenant_id=tenant_id)
        stmt = (
            pg_insert(RevokedEmbedToken)
            .values(
                jti=jti,
                tenant_id=tenant_id,
                revoked_by=revoked_by,
                expires_at=expires_at,
            )
            .on_conflict_do_update(
                index_elements=[
                    RevokedEmbedToken.jti, RevokedEmbedToken.tenant_id,
                ],
                set_={
                    "revoked_by": revoked_by,
                    "expires_at": expires_at,
                    "revoked_at": datetime.now(timezone.utc),
                },
            )
        )
        await db.execute(stmt)
        await db.commit()
    # H-05 fix: acquire lock before touching the cache
    async with _cache_lock:
        _remember(str(jti), tenant_id)


async def prune_expired_tokens() -> int:
    async for db in get_system_db():
        now = datetime.now(timezone.utc)
        result = await db.execute(
            delete(RevokedEmbedToken).where(
                RevokedEmbedToken.expires_at <= now
            )
        )
        await db.commit()
        return result.rowcount
    return 0
