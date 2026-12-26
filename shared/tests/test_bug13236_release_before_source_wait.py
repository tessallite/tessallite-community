"""Bug-13236: no read-only metadata transaction waits on a source.

A BigQuery query hung on a dead connection while the query router's session sat
"idle in transaction" for four hours; tenant deletion could not take its locks.
Owner decision 2026-11-07: a transaction that only read is ended before the
source wait; one that wrote or locked is left to the deadline kill.

Test escape: nothing observed the caller's transaction during a source call.
Guard: this file (classification, release decision on a real PostgreSQL
connection, and the executor entry with a blocked source). Tier: T2.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared import source_executor
from shared.db import session as db_session
from shared.db.models import SystemTenant
from shared.db.model_write_lock_guard import statement_holds_state
from shared.db.transaction_release import (
    release_read_only_transaction,
    release_task_sessions,
    track_session,
    untrack_session,
)


@pytest.mark.parametrize(
    ("statement", "holds"),
    [
        ("SELECT id FROM project_connections WHERE id = $1", False),
        ("  (SELECT 1) UNION (SELECT 2)", False),
        ("WITH x AS (SELECT 1) SELECT * FROM x", False),
        ("SHOW search_path", False),
        ("/* tag */ SELECT 1", False),
        ("BEGIN", False),
        ("COMMIT", False),
        ("SAVEPOINT sa_savepoint_1", False),
        ("SELECT * FROM models WHERE id = 1 FOR UPDATE", True),
        ("SELECT * FROM t FOR NO KEY UPDATE SKIP LOCKED", True),
        ("SELECT * FROM t FOR SHARE", True),
        ("SELECT pg_advisory_xact_lock(42)", True),
        ("/* tessallite-model-lock:7 */ SELECT pg_advisory_xact_lock(7)", True),
        ("SELECT set_config('app.x', '1', true)", True),
        ("WITH d AS (DELETE FROM t RETURNING id) SELECT * FROM d", True),
        ("UPDATE aggregate_definitions SET hit_count = hit_count + 1", True),
        ("INSERT INTO query_log VALUES (1)", True),
        ("SET LOCAL lock_timeout = '5s'", True),
        ("CREATE TEMP TABLE x (id int)", True),
        ("LOCK TABLE models IN SHARE MODE", True),
    ],
)
def test_only_plain_reads_leave_a_transaction_releasable(statement, holds):
    assert statement_holds_state(statement) is holds


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(db_session.settings.SYSTEM_DATABASE_URL)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _backend_state(factory, pid: int) -> str:
    async with factory() as observer:
        return (await observer.execute(
            text("SELECT state FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid},
        )).scalar_one()


@pytest.mark.asyncio
async def test_a_read_only_transaction_is_ended_and_its_backend_left_idle(session_factory):
    async with session_factory() as session:
        pid = (await session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        assert await _backend_state(session_factory, pid) == "idle in transaction"
        assert await release_read_only_transaction(session) is True
        assert not session.in_transaction()
        assert await _backend_state(session_factory, pid) == "idle"


@pytest.mark.asyncio
async def test_a_statement_cancelled_by_a_deadline_closes_its_session(session_factory):
    """Bug-17512: a caller deadline cancels a metadata statement mid-flight.
    Closing that session must not raise from the write-lock guard's transaction
    listener, and no transaction may stay open on the server."""
    session = session_factory()
    pid = (await session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.3):
            await session.execute(text("SELECT pg_sleep(30)"))
    await session.close()
    async with session_factory() as observer:
        state = (await observer.execute(
            text("SELECT state FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid},
        )).scalar_one_or_none()
    assert state in (None, "idle"), state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "statement",
    [
        "SELECT pg_advisory_xact_lock(913236)",
        "SELECT set_config('app.bug13236', '1', true)",
        "CREATE TEMP TABLE bug13236_scratch (id int)",
    ],
)
async def test_a_transaction_that_holds_state_is_never_ended_early(session_factory, statement):
    async with session_factory() as session:
        await session.execute(text(statement))
        assert await release_read_only_transaction(session) is False
        assert session.in_transaction()
        await session.rollback()


@pytest.mark.asyncio
async def test_pending_orm_changes_are_never_committed_early(session_factory):
    async with session_factory() as session:
        await session.execute(text("SELECT 1"))
        session.add(SystemTenant(slug="bug13236-never-written", display_name="x"))
        assert await release_read_only_transaction(session) is False
        assert session.in_transaction()
        await session.rollback()


@pytest.mark.asyncio
async def test_a_wait_on_the_router_ends_only_the_running_tasks_read_only_transactions(session_factory):
    """Model-service reaches sources through query-router HTTP calls; before such a
    wait the running task's tracked sessions are released, nobody else's."""
    async with session_factory() as own, session_factory() as other, session_factory() as untracked:
        own_pid = (await own.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        untracked_pid = (await untracked.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        track_session(own)
        other_task_ready, other_task_done = asyncio.Event(), asyncio.Event()

        async def other_request():
            await other.execute(text("SELECT 1"))
            track_session(other)
            other_task_ready.set()
            await other_task_done.wait()
            untrack_session(other)

        other_task = asyncio.create_task(other_request())
        try:
            await other_task_ready.wait()
            assert await release_task_sessions() == 1
            # The released connection may return to the pool and serve the
            # observer itself; either way it no longer holds a transaction.
            assert not own.in_transaction()
            assert await _backend_state(session_factory, own_pid) != "idle in transaction"
            assert other.in_transaction()
            assert await _backend_state(session_factory, untracked_pid) == "idle in transaction"
        finally:
            other_task_done.set()
            await other_task
            untrack_session(own)
        await other.rollback()
        await untracked.rollback()


@pytest.mark.asyncio
async def test_a_task_whose_transaction_holds_state_keeps_it_across_the_router_wait(session_factory):
    async with session_factory() as session:
        await session.execute(text("SELECT pg_advisory_xact_lock(913237)"))
        track_session(session)
        try:
            assert await release_task_sessions() == 0
            assert session.in_transaction()
        finally:
            untrack_session(session)
            await session.rollback()


@pytest.mark.asyncio
async def test_no_session_or_test_double_is_left_untouched():
    assert await release_read_only_transaction(None) is False
    assert await release_read_only_transaction(SimpleNamespace(info={})) is False


@pytest.mark.asyncio
async def test_the_caller_session_is_out_of_its_transaction_while_the_source_runs(
    monkeypatch, session_factory,
):
    observed: dict[str, bool] = {}
    release = asyncio.Event()

    async def blocked_source(_conn, _sql, **_kwargs):
        observed["in_transaction"] = session.in_transaction()
        await release.wait()
        return [{"v": 1}], ["v"]

    monkeypatch.setitem(source_executor._DISPATCH, "bigquery", blocked_source)
    conn = SimpleNamespace(connection_type="bigquery", config={}, encrypted_credentials=b"x")
    monkeypatch.setattr(source_executor, "_guard_unconfigured", lambda _conn: None)
    async with session_factory() as session:
        await session.execute(text("SELECT 1"))
        task = asyncio.create_task(source_executor.execute_source_sql(
            conn, "SELECT 1", tenant_session=session, purpose="user_query",
        ))
        while "in_transaction" not in observed and not task.done():
            await asyncio.sleep(0.01)
        release.set()
        rows, _columns = await task
    assert rows == [{"v": 1}]
    assert observed["in_transaction"] is False
