"""Atomic LocalUser token-version invalidation helpers."""
from __future__ import annotations

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from shared.db.models import LocalUser
from shared.auth import authority_fence


async def bump_local_user_token_version(
    db: AsyncSession,
    user: LocalUser,
) -> int:
    """Atomically increment ``LocalUser.token_version`` and align ORM state.

    The helper intentionally does not commit. Existing route/JIT transactions
    decide when the security mutation and its audit record become durable.
    Only this account's authority is held exclusively, so other accounts and a
    running publication are not blocked.
    """
    await authority_fence.acquire_authority_fence(db, accounts=[authority_fence.account_key(user)])
    result = await db.execute(
        update(LocalUser)
        .where(LocalUser.id == user.id)
        .values(
            token_version=LocalUser.token_version + 1,
            recovery_password_hash=None,
            recovery_password_expires_at=None,
        )
        .returning(LocalUser.token_version)
    )
    new_version = result.scalar_one_or_none()
    if new_version is None:
        raise ValueError("LocalUser row not found while bumping token_version")
    try:
        set_committed_value(user, "token_version", int(new_version))
    except AttributeError:
        # Unit tests use lightweight stand-ins; real route/JIT paths pass ORM
        # instances where set_committed_value protects the identity map.
        user.token_version = int(new_version)
    return int(new_version)


async def bump_tenant_token_versions(db: AsyncSession) -> int:
    """Increment every account's ``token_version`` in the session's tenant.

    Every access and refresh token issued before the call stops validating,
    which ends browser sessions and the gateway sessions built on them. Like
    the single-account helper it does not commit; returns the account count.

    Called after the tenant disable has committed. The disable took the
    tenant authority exclusively, so no sign-in that saw the tenant active is
    still minting. The fence is shared: a request that wrote an account row
    before the disable reaches its commit fence, is refused there and rolls
    back, which releases the row this update waits for.
    """
    await authority_fence.acquire_authority_fence(db, exclusive=False)
    result = await db.execute(update(LocalUser).values(token_version=LocalUser.token_version + 1))
    return int(result.rowcount or 0)
