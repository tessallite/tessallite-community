"""Order authority mutations and publication commits at the system DB owner.

Remote workload binding happens first. Then publication takes shared authority
locks before project/model locks; authority writers take exclusive locks before
their own row/definition locks. The system transaction holding these locks ends
only after the tenant transaction commits, rolls back or closes. No stored epoch
or process-local mutex participates in the correctness decision.

Lock order is tenant, then projects, then accounts, each set in sorted order.
A writer of named projects or accounts holds the tenant authority shared, so
unrelated accounts and projects stay independent of a running publication.
"""
from __future__ import annotations

from collections.abc import Iterable
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from shared.auth.identity import canonical_email, is_service_identity
from shared.config.settings import get_settings
from shared.db.model_lock import _reject_autocommit

_HELD = "authority_commit_fence"
_LISTENER = "authority_commit_fence_listener"
_CALENDAR_PUBLICATION = "calendar_publication_fence"
_ADMIN_SCOPE = "system-admin"


async def access_token_expired(system_db: AsyncSession, expires_at: int) -> bool:
    """Use the authority owner's clock when deciding token expiry under its lock."""
    now = await system_db.scalar(select(func.clock_timestamp()))
    return expires_at < int(now.timestamp())


@dataclass
class _HeldFence:
    system_db: AsyncSession
    tenant_id: str
    exclusive: bool
    system_admin: bool
    projects: frozenset[str]
    projects_exclusive: bool
    accounts: frozenset[str]
    accounts_exclusive: bool
    storage_db: AsyncSession | None = None


async def lock_system_authority(
    system_db: AsyncSession, *, tenant_id: str | None = None,
    project_id: str | None = None, account: str | None = None, shared: bool = False,
) -> None:
    """Hold the existing system transaction's authority lock until it ends.

    None denotes the canonical system administrator authority. Tenant slugs are
    exact identities; a hash collision only serializes unrelated authorities.
    An account is named by its canonical e-mail within its tenant.
    The two-int advisory namespace is separate from model locks' bigint keys.
    """
    scope = (
        f"project:{tenant_id}:{project_id}" if project_id is not None
        else f"account:{tenant_id}:{account}" if account is not None
        else _ADMIN_SCOPE if tenant_id is None else f"tenant:{tenant_id}"
    )
    await _lock_system_scope(system_db, scope=scope, shared=shared)


async def lock_calendar_storage(system_db: AsyncSession, *, tenant_id: str, shared: bool = False) -> None:
    """Coordinate calendar builds with publication and source route changes."""
    await _lock_system_scope(system_db, scope=f"calendar-storage:{tenant_id}", shared=shared)
    # Source probes and builds can span several individually bounded calls.
    await system_db.execute(text("SET LOCAL idle_in_transaction_session_timeout = 0"))


@asynccontextmanager
async def publication_tenant_db(tenant_id, tenant_sessions, *, publish=True):
    """Order publication with Generate before using the regular DB pools."""
    from shared.db.session import calendar_storage_guard_db

    async with AsyncExitStack() as stack:
        fence = None
        if publish:
            fence = await stack.enter_async_context(calendar_storage_guard_db())
            await lock_calendar_storage(fence, tenant_id=tenant_id, shared=True)
        sessions = await stack.enter_async_context(aclosing(tenant_sessions(tenant_id)))
        async for session in sessions:
            if fence is not None:
                session.info[_CALENDAR_PUBLICATION] = fence
            yield session
            return
        raise HTTPException(status_code=500, detail="tenant database session unavailable")


async def _lock_system_scope(system_db: AsyncSession, *, scope: str, shared: bool) -> None:
    function = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    try:
        await _reject_autocommit(system_db)
        await system_db.execute(text(
            "WITH prior AS MATERIALIZED (SELECT current_setting('lock_timeout') AS value), "
            "bounded AS MATERIALIZED (SELECT set_config('lock_timeout', :timeout, true), value FROM prior), "
            f"locked AS MATERIALIZED (SELECT {function}(hashtext(:namespace), hashtext(:scope)), value FROM bounded) "
            "SELECT set_config('lock_timeout', value, true) FROM locked"
        ), {"namespace": "tessallite-authority", "scope": scope,
            "timeout": f"{get_settings().MODEL_DEFINITION_LOCK_TIMEOUT_SECONDS}s"})
    except Exception as exc:
        if isinstance(exc, DBAPIError) and getattr(getattr(exc, "orig", None), "sqlstate", None) == "55P03":
            raise HTTPException(status_code=409, detail=(
                "Account authority changed or is busy. Retry the operation."
            )) from exc
        from shared.auth.middleware import _is_backend_unavailable

        if _is_backend_unavailable(exc):
            raise HTTPException(status_code=503, detail="Account authority could not be coordinated. Retry shortly.") from exc
        raise


def _release_after_transaction(session, transaction) -> None:
    if transaction.parent is None:
        held = session.info.pop(_HELD, None)
        if held is not None:
            # SQLAlchemy transaction events run in its async adapter's greenlet.
            # Closing here rolls back the lock-only system transaction after the
            # tenant outcome; it also returns the connection without a new task.
            held.system_db.sync_session.close()
            if held.storage_db is not None:
                held.storage_db.sync_session.close()


def held_tenant_authority(session: Session, tenant_id: str) -> AsyncSession | None:
    """Return the system transaction already fencing this tenant session."""
    held = session.info.get(_HELD)
    return held.system_db if held is not None and held.tenant_id == tenant_id else None


def release_calendar_storage_with_publication(tenant_db: AsyncSession) -> None:
    """Hand the calendar guard to the final publication transaction."""
    held = tenant_db.info.get(_HELD)
    if held is not None:
        storage_db = tenant_db.info.pop(_CALENDAR_PUBLICATION, None)
        if storage_db is not None:
            held.storage_db = storage_db


def account_key(user) -> str:
    """Legacy blank addresses have no usable email scope until repaired."""
    return canonical_email(user.email) or f"legacy-account:{user.id}"


async def fence_binding_targets(
    db: AsyncSession, project_id, identities: Iterable[str], *, actor=None, account_id=None,
) -> None:
    """Pin existing recipients across the project/account lock wait.

    A grant can name a principal without a local account. A disappearing
    account, however, must never turn into such a grant while we wait.
    """
    from shared.db.models import LocalUser

    emails = {canonical_email(name) for name in identities if not is_service_identity(name)}
    if actor and not is_service_identity(actor):
        emails.add(canonical_email(actor))
    if "" in emails:
        raise HTTPException(status_code=422, detail="Binding identity cannot be blank")

    async def recipients():
        if not emails:
            return {}
        email = func.lower(LocalUser.email)
        if len(emails) == 1:
            key = next(iter(emails))
            return {key: await db.scalar(select(LocalUser.id).where(email == key))}
        rows = await db.execute(select(email, LocalUser.id).where(email.in_(emails)))
        return dict(rows.all())

    intended = await recipients()
    await acquire_authority_fence(db, project_id=project_id, accounts=emails)
    if intended != await recipients() or (
        account_id is not None and intended.get(canonical_email(actor)) != account_id
    ):
        raise HTTPException(status_code=409, detail="Binding recipient changed. Retry the operation.")


async def acquire_authority_fence(
    tenant_db: AsyncSession, *, tenant_id: str | None = None,
    exclusive: bool = True, system_admin: bool = False, system_db: AsyncSession | None = None,
    project_id=None, project_ids: Iterable = (), accounts: Iterable[str] = (),
) -> AsyncSession:
    """Fence a tenant transaction; return its system session for authority reads.

    With no project or account named, ``exclusive`` applies to the tenant
    authority. Naming projects (``project_id`` and ``project_ids``) or accounts
    (canonical e-mails) holds the tenant shared and applies ``exclusive`` to
    each named scope. A later call in the same transaction is covered by what is
    held, or adds account locks when none are held yet (accounts come last in
    the lock order); any other widening must use a separate transaction.

    Reuse a supplied read-only system session so a capped pool is not consumed
    twice by the same request. Call before any project/model/authority row lock.
    The transaction-end listener owns release, including exception/close paths.
    """
    held = tenant_db.info.get(_HELD)
    tenant_id = tenant_id or (held.tenant_id if held is not None else tenant_db.info.get("tenant_id"))
    if not isinstance(tenant_id, str) or not tenant_id:
        raise ValueError("A tenant identity is required to coordinate account authority")
    bound_tenant = tenant_db.info.get("tenant_id")
    if isinstance(bound_tenant, str) and bound_tenant != tenant_id:
        raise ValueError("Account authority does not match the tenant session")
    tenant_db.info.setdefault("tenant_id", tenant_id)
    projects = frozenset(str(project) for project in (
        *project_ids, *((project_id,) if project_id is not None else ()),
    ))
    account_keys = frozenset(canonical_email(account) for account in accounts)
    if any(not account for account in account_keys):
        raise ValueError("An account identity is required to coordinate account authority")
    narrow = bool(projects or account_keys)
    if held is not None:
        return await _extend_held_fence(held, tenant_id, exclusive, system_admin, narrow, projects, account_keys)

    # Even if acquisition fails, session close must end a tenant transaction.
    # This takes no model/authority row lock and performs no external probe.
    await tenant_db.connection()
    if system_db is None:
        from shared.db.session import SystemSessionLocal

        system_db = SystemSessionLocal()
    if system_db.new or system_db.dirty or system_db.deleted:
        raise ValueError("The authority fence requires a read-only system transaction")
    try:
        if system_admin:
            await lock_system_authority(system_db, shared=True)
        await lock_system_authority(system_db, tenant_id=tenant_id, shared=narrow or not exclusive)
        for project in sorted(projects):
            await lock_system_authority(system_db, tenant_id=tenant_id, project_id=project, shared=not exclusive)
        for account in sorted(account_keys):
            await lock_system_authority(system_db, tenant_id=tenant_id, account=account, shared=not exclusive)
    except BaseException:
        await system_db.close()
        raise
    tenant_db.info[_HELD] = _HeldFence(
        system_db, tenant_id, exclusive and not narrow, system_admin,
        projects, exclusive, account_keys, exclusive,
    )
    if not tenant_db.info.get(_LISTENER):
        event.listen(tenant_db.sync_session, "after_transaction_end", _release_after_transaction)
        tenant_db.info[_LISTENER] = True
    return system_db


async def _extend_held_fence(
    held: _HeldFence, tenant_id: str, exclusive: bool, system_admin: bool, narrow: bool,
    projects: frozenset[str], accounts: frozenset[str],
) -> AsyncSession:
    """Reuse the transaction's fence, adding account locks only in lock order."""
    retry = HTTPException(status_code=409, detail="Retry authority changes in a separate transaction.")
    if held.tenant_id != tenant_id or system_admin and not held.system_admin:
        raise retry
    if held.exclusive:
        return held.system_db
    if not narrow:
        if exclusive:
            raise retry
        return held.system_db
    if not projects <= held.projects or projects and exclusive and not held.projects_exclusive:
        raise retry
    if accounts <= held.accounts and (not accounts or not exclusive or held.accounts_exclusive):
        return held.system_db
    if held.accounts:
        raise retry
    for account in sorted(accounts):
        await lock_system_authority(held.system_db, tenant_id=tenant_id, account=account, shared=not exclusive)
    held.accounts, held.accounts_exclusive = accounts, exclusive
    return held.system_db
