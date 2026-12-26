"""Live tenant admission at metadata, source and publication boundaries."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.sql.elements import RollbackToSavepointClause
from sqlalchemy.util.concurrency import await_only


ADVISORY_UNLOCK = "scheduled_tenant_advisory_unlock"
SCHEMA_READINESS = "tenant_schema_readiness"
TENANT_MAINTENANCE = "_tenant_maintenance"
_METADATA_SESSION = "_tenant_metadata_session"
_PUBLICATION_GUARD = "_tenant_publication_guard"


@dataclass
class ScheduledTenantWork:
    tenant_id: str
    suspended: bool = False


_scheduled_tenant_work: ContextVar[ScheduledTenantWork | None] = ContextVar(
    "scheduled_tenant_work", default=None,
)
_admitted_task: ContextVar[tuple[ScheduledTenantWork, asyncio.Task | None] | None] = ContextVar(
    "admitted_scheduled_tenant_task", default=None,
)


@contextmanager
def scheduled_tenant_work(tenant_id: str) -> Iterator[ScheduledTenantWork]:
    """Bind the scheduler visit's tenant across metadata commits and source calls."""
    work = ScheduledTenantWork(tenant_id)
    token = _scheduled_tenant_work.set(work)
    try:
        yield work
    finally:
        _scheduled_tenant_work.reset(token)


def current_scheduled_tenant_work() -> ScheduledTenantWork | None:
    return _scheduled_tenant_work.get()


@asynccontextmanager
async def admit_tenant_statement(
    tenant_id: str, *, authority_db: AsyncSession | None = None,
) -> AsyncIterator[None]:
    """Keep live tenant authority through the requested boundary."""
    from shared.auth.authority_fence import lock_system_authority
    from shared.db.session import SystemSessionLocal, TenantDisabledError, require_active_tenant

    work = current_scheduled_tenant_work()
    if work is not None and work.tenant_id != tenant_id:
        work = None
    if work is not None and work.suspended:
        raise TenantDisabledError()
    try:
        if authority_db is not None:
            await require_active_tenant(tenant_id, db=authority_db)
            yield
        else:
            async with SystemSessionLocal() as system:
                await lock_system_authority(system, tenant_id=tenant_id, shared=True)
                await require_active_tenant(tenant_id, db=system)
                yield
    except TenantDisabledError:
        if work is not None:
            work.suspended = True
        raise


@asynccontextmanager
async def admit_scheduled_tenant_work() -> AsyncIterator[None]:
    """Order one new unit of work with tenant suspension.

    Keep the shared authority lock through the dispatch boundary. The caller
    ends the guard before starting a different statement or handing off a
    streamed batch. A refusal stays latched for the remainder of the visit,
    including when an executor catches it on a best-effort failure path.
    """
    work = current_scheduled_tenant_work()
    if work is None:
        yield
        return
    from shared.db.session import TenantDisabledError

    if work.suspended:
        raise TenantDisabledError()
    task = asyncio.current_task()
    admitted = _admitted_task.get()
    if admitted is not None and admitted[0] is work and admitted[1] is task:
        # An ORM commit can flush on the same task before publishing. Reuse its
        # lock even if a suspension writer is already queued behind it.
        yield
        return

    async with admit_tenant_statement(work.tenant_id):
        token = _admitted_task.set((work, task))
        try:
            yield
        finally:
            _admitted_task.reset(token)


def install_tenant_session_admission(session: AsyncSession) -> None:
    """Bind ORM connections and fence publication through the real transaction end."""
    from shared.auth.authority_fence import held_tenant_authority

    @event.listens_for(session.sync_session, "after_begin")
    def bind_session(sync_session, _transaction, connection):
        # Execution options live on this checkout, outside the pooled info dict.
        connection.execution_options(**{_METADATA_SESSION: sync_session})

    @event.listens_for(session.sync_session, "before_commit")
    def fence_commit(sync_session):
        tenant_id = sync_session.info["tenant_id"]
        if sync_session.in_nested_transaction() or sync_session.info.get(TENANT_MAINTENANCE):
            return
        if held := held_tenant_authority(sync_session, tenant_id):
            await_only(_check_tenant_admission(tenant_id, authority_db=held))
            return
        # Flush under per-statement admission before taking the publication
        # lock. Flush can wait on tenant rows held by another transaction.
        sync_session.flush()
        guard = admit_tenant_statement(tenant_id)
        await_only(guard.__aenter__())
        sync_session.info[_PUBLICATION_GUARD] = guard

    @event.listens_for(session.sync_session, "after_transaction_end")
    def release_commit(sync_session, transaction):
        if transaction.parent is None:
            guard = sync_session.info.pop(_PUBLICATION_GUARD, None)
            if guard is not None:
                await_only(guard.__aexit__(None, None, None))


async def _check_tenant_admission(tenant_id: str, *, authority_db: AsyncSession | None) -> None:
    async with admit_tenant_statement(tenant_id, authority_db=authority_db):
        pass


def install_tenant_metadata_admission(engine: AsyncEngine, tenant_id: str) -> None:
    """Fence each metadata statement of a scheduler visit at dispatch.

    Request work is admitted when it starts: sign-in, token refresh and every
    new tenant session check that the tenant is active, and disabling a tenant
    closes its sessions (owner decision, 9 Dec 2026). A request that has
    started may finish its metadata reads. A scheduler visit runs on one
    session for a long time, so each of its statements is still admitted and a
    refusal stays latched for the rest of the visit.
    """
    from shared.auth.authority_fence import held_tenant_authority

    def guard_dispatch(execute):
        def dispatch(cursor, statement, *args):
            work = current_scheduled_tenant_work()
            if work is None or work.tenant_id != tenant_id:
                return None
            # SQLAlchemy passes the execution context last, with or without
            # a parameter argument depending on the dialect event.
            context = args[-1]
            options = context.execution_options
            session = options.get(_METADATA_SESSION)
            if (
                options.get(ADVISORY_UNLOCK)
                or options.get(SCHEMA_READINESS)
                or isinstance(getattr(context.compiled, "statement", None), RollbackToSavepointClause)
            ):
                return None
            if session is not None:
                if session.info.get(TENANT_MAINTENANCE) or _PUBLICATION_GUARD in session.info:
                    return None
                authority_db = held_tenant_authority(session, tenant_id)
            else:
                authority_db = None
            if authority_db is not None:
                await_only(_check_tenant_admission(tenant_id, authority_db=authority_db))
                return None
            guard = admit_scheduled_tenant_work()
            # The dialect event runs in SQLAlchemy's async adapter greenlet.
            await_only(guard.__aenter__())
            try:
                execute(cursor, statement, *args[:-1])
            finally:
                await_only(guard.__aexit__(None, None, None))
            return True

        return dispatch

    dialect = engine.sync_engine.dialect
    event.listen(dialect, "do_execute", guard_dispatch(dialect.do_execute))
    event.listen(dialect, "do_execute_no_params", guard_dispatch(dialect.do_execute_no_params))
    event.listen(dialect, "do_executemany", guard_dispatch(dialect.do_executemany))
