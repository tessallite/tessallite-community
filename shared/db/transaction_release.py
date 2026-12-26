"""End a caller's read-only metadata transaction before a source wait (Bug-13236).

A service that waits on a source while its session sits "idle in transaction"
keeps every lock that transaction took; tenant deletion, schema migrations and
other tenant operations then wait for the source. Owner decision 2026-11-07:
a transaction that has only read is ended before the wait; a transaction that
wrote, locked rows, took a transaction-scoped lock or setting, or ran DDL is
left alone and is killed with its source call at the call's deadline.

Ending it is a commit: every Tessallite session factory sets
``expire_on_commit=False``, so objects the caller loaded stay usable, and the
next statement on the session simply begins a new transaction. Whether the
transaction only read is decided from the statements its connection actually
ran (``model_write_lock_guard.transaction_holds_state``), not from code shape.
"""
from __future__ import annotations

import asyncio
import logging
import weakref
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.model_write_lock_guard import transaction_holds_state

logger = logging.getLogger(__name__)

#: Tenant sessions open in this process, each tagged with the task that owns it.
_open_sessions: "weakref.WeakSet[AsyncSession]" = weakref.WeakSet()
_OWNER_KEY = "bug13236_owner_task"


async def release_read_only_transaction(session: Any) -> bool:
    """Commit ``session``'s transaction when it has only read; report whether it did.

    Anything other than a real ``AsyncSession`` (no session, a test double) is
    left untouched, as is a session with pending ORM changes or an open
    savepoint.
    """
    if not isinstance(session, AsyncSession) or not session.in_transaction():
        return False
    if session.in_nested_transaction() or session.new or session.dirty or session.deleted:
        return False
    connection = await session.connection()
    if transaction_holds_state(connection.sync_connection):
        return False
    await session.commit()
    logger.debug("released read-only metadata transaction before a source wait")
    return True


def track_session(session: AsyncSession) -> None:
    """Register ``session`` as owned by the running task.

    Model-service reaches sources only through query-router HTTP calls, so its
    handlers have no source executor to pass a session to; the router helpers
    release the running task's sessions with ``release_task_sessions`` instead.
    """
    task = asyncio.current_task()
    if task is None:
        return
    session.info[_OWNER_KEY] = weakref.ref(task)
    _open_sessions.add(session)


def untrack_session(session: AsyncSession) -> None:
    _open_sessions.discard(session)
    session.info.pop(_OWNER_KEY, None)


async def release_task_sessions() -> int:
    """End every read-only transaction the running task holds; return how many.

    Called before a wait on another service that waits on a source. Sessions of
    other tasks are never touched: they may be mid-statement.
    """
    task = asyncio.current_task()
    released = 0
    for session in list(_open_sessions):
        owner = session.info.get(_OWNER_KEY)
        if owner is not None and owner() is task and await release_read_only_transaction(session):
            released += 1
    return released
