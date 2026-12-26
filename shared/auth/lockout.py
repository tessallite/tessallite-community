"""Per-account login lockout (G-021-04).

Stored in ``tess_system.login_lockouts`` by tenant slug and canonical email.
System-admin sign-in has its own scope. PostgreSQL serializes admission and
verification for a scope/email pair, including before its first failure row
exists. The transaction ends at commit, rollback, or disconnect. Replicas
share the same lock and durable counter; the configured window governs expiry.

Pre-migration bootstrap: the table is created by migration 0212, so a system
whose schema is behind that migration cannot serve lockout queries. The
login-gated migration path (deploy migrate-then-serve, first-install
post-deploy) must still be able to authenticate, so every public helper here
fails OPEN (no lockout) when the table does not exist, with a rollback so the
session is left usable. Any other database error still raises.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from math import ceil

from fastapi import HTTPException, status
from sqlalchemy import case, delete, func, null, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth.identity import canonical_email
from shared.config.settings import get_settings
from shared.db.models import LoginLockout
from shared.db.pre_migration import is_missing_table_error
from shared.refresh_lock_core import lock_id

SYSTEM_SCOPE = "__system__"

_MAX_FAILURES = get_settings().TESSALLITE_LOGIN_LOCKOUT_MAX_FAILURES
_LOCKOUT = timedelta(seconds=get_settings().TESSALLITE_LOGIN_LOCKOUT_SECONDS)


class AccountLocked(HTTPException):
    """The account has exhausted its sign-in allowance."""


async def serialize_discovery(db: AsyncSession, email: str) -> None:
    """Keep scans for the same account from taking tenant locks out of order."""
    if _MAX_FAILURES > 0:
        key = lock_id(f"login-discovery:{canonical_email(email)}")
        await db.execute(select(func.pg_advisory_xact_lock(key)))


async def _get(
    db: AsyncSession,
    scope_key: str,
    email: str,
    *,
    for_update: bool = False,
) -> LoginLockout | None:
    statement = select(LoginLockout).where(
        LoginLockout.scope_key == scope_key,
        LoginLockout.email_canonical == canonical_email(email),
    )
    if for_update:
        statement = statement.with_for_update()
    result = await db.execute(statement)
    return result.scalar_one_or_none()


async def assert_not_locked(
    db: AsyncSession,
    scope_key: str,
    email: str,
    *,
    serialize: bool = False,
) -> None:
    # 0 = account locking disabled. Return before touching the
    # database so a disabled lockout costs nothing and takes no row lock.
    if _MAX_FAILURES <= 0:
        return
    if serialize:
        # Read the quota in a separate statement so READ COMMITTED sees any
        # preceding attempt's outcome after the advisory lock is granted.
        key = lock_id(f"login:{scope_key}:{canonical_email(email)}")
        await db.execute(select(func.pg_advisory_xact_lock(key)))
    try:
        row = await _get(db, scope_key, email)
    except ProgrammingError as exc:
        if is_missing_table_error(exc):
            await db.rollback()
            return  # pre-migration: lockout unavailable; fail open for bootstrap
        raise
    if row is None or row.locked_until is None:
        return
    # Bug-9833: raising the threshold for an isolated demo profile must also
    # make a row locked under the lower default immediately usable. A
    # successful login then deletes that stale counter through the normal path.
    if row.failed_count < _MAX_FAILURES:
        return
    until = row.locked_until
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    remaining = (until - datetime.now(timezone.utc)).total_seconds()
    if remaining > 0:
        raise AccountLocked(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Try again later.",
            headers={"Retry-After": str(ceil(remaining))},
        )


async def record_login_failure(
    db: AsyncSession, scope_key: str, email: str, *, commit: bool = True,
) -> None:
    # Disabled lockout is a no-op: no row is created for arbitrary submitted
    # e-mail addresses. Successful sign-in still clears an older row.
    if _MAX_FAILURES <= 0:
        return
    try:
        email_c = canonical_email(email)
        now = datetime.now(timezone.utc)
        table = LoginLockout.__table__
        locked_until = table.c.locked_until
        expired = locked_until.is_not(None) & (locked_until <= now)
        stale = locked_until.is_(None) & (table.c.updated_at <= now - _LOCKOUT)
        next_count = case(
            (expired | stale, 1),
            else_=func.coalesce(table.c.failed_count, 0) + 1,
        )
        statement = (
            pg_insert(LoginLockout)
            .values(
                scope_key=scope_key,
                email_canonical=email_c,
                failed_count=1,
                locked_until=now + _LOCKOUT if _MAX_FAILURES == 1 else None,
                updated_at=now,
            )
            .on_conflict_do_update(
                constraint="uq_login_lockout_scope_email",
                set_={
                    "failed_count": next_count,
                    # Retain an active deadline for failures already in flight.
                    "locked_until": (
                        case(
                            (locked_until > now, locked_until),
                            (next_count >= _MAX_FAILURES, now + _LOCKOUT),
                            (expired, null()),
                            else_=locked_until,
                        )
                        if _MAX_FAILURES > 0
                        else null()
                    ),
                    # The transaction may have waited for an earlier verifier.
                    "updated_at": now,
                },
            )
        )
        # The unique-key conflict path takes the row lock inside PostgreSQL,
        # closing the absent-row gap between SELECT and INSERT.  It also
        # naturally waits for a concurrent reset/delete and then retries the
        # insert against the post-reset state.
        await db.execute(statement)
        if commit:
            await db.commit()
    except ProgrammingError as exc:
        if is_missing_table_error(exc):
            await db.rollback()
            return  # pre-migration: failure counter unavailable; fail open
        raise


async def record_login_success(db: AsyncSession, scope_key: str, email: str) -> None:
    try:
        row = await _get(db, scope_key, email, for_update=True)
        if row is not None:
            await db.delete(row)
            await db.flush()
    except ProgrammingError as exc:
        if is_missing_table_error(exc):
            await db.rollback()
            return  # pre-migration: nothing to clear; fail open
        raise


async def prune_login_failures(
    db: AsyncSession | None = None, *, now: datetime | None = None,
) -> int:
    """Delete expired or stale login-failure rows and return the count."""
    current = now or datetime.now(timezone.utc)
    stale_before = current - _LOCKOUT
    condition = (
        (LoginLockout.locked_until.is_not(None) & (LoginLockout.locked_until <= current))
        | (LoginLockout.locked_until.is_(None) & (LoginLockout.updated_at <= stale_before))
    )

    async def _prune(session: AsyncSession) -> int:
        result = await session.execute(delete(LoginLockout).where(condition))
        await session.commit()
        return int(result.rowcount or 0)

    if db is not None:
        return await _prune(db)
    from shared.db.session import SystemSessionLocal

    async with SystemSessionLocal() as session:
        return await _prune(session)


async def clear_login_failures(
    db: AsyncSession, scope_key: str, email: str | None = None, *, commit: bool = True,
) -> int:
    """Administrative release of one account's lock, or every lock in a scope."""
    statement = delete(LoginLockout).where(LoginLockout.scope_key == scope_key)
    if email is not None:
        statement = statement.where(LoginLockout.email_canonical == canonical_email(email))
    try:
        result = await db.execute(statement)
        if commit:
            await db.commit()
        return int(result.rowcount or 0)
    except ProgrammingError as exc:
        if is_missing_table_error(exc):
            await db.rollback()
            return 0
        raise
