"""An agent webhook event awaiting a retry is recorded in the database.

An event waiting out the 10 / 60 / 300 second back-off has a committed
undelivered entry, even when the first write of that entry fails for longer
than the short recovery waits, so a restart during the back-off cannot lose
it. An entry the operator discards or resolves while an attempt or a write
is outstanding stays that way, even once PostgreSQL no longer knows whether
the first write committed, and no attempt is sent while the entry's state
cannot be read. A first write PostgreSQL has reported aborted, or one that
failed before its commit was sent, is written again, even once that
transaction's outcome is forgotten. A first write that commits while its
recovery is reading the entry keeps its retries, and recovery leaves the
outcome a manual retry recorded meanwhile in place. A failure's update
outlasting the short recovery waits is still recorded, and recovery ends
when the tenant is removed.

Real PostgreSQL rows in ``agent_webhook_dlq``; only the HTTP attempt, the
back-off wait and, where stated, a lost database connection, the tenant
registry or a transaction status are replaced.

Covers Bug-13555, Bug-17412, Bug-17413, Bug-17414, Bug-17430, Bug-17431,
Bug-17432, Bug-17463, Bug-17464, Bug-17465, Bug-17589, Bug-17651, Bug-17652
and Bug-17653.
"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import aclosing, asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from prometheus_client import REGISTRY
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db import session as db_session
from shared.db.models import AgentWebhookDlq, AuditEvent, Project, ProjectAgentConfig
from src.api import conversations, webhooks as webhooks_api
from src.webhooks import dispatcher

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="requires an explicit disposable database"),
]

_TABLES = ("project_agent_configs", "agent_webhook_dlq", "audit_events")
_RECEIVER_DOWN = (False, 503, "HTTP 503: receiver unavailable")
_RECEIVER_UP = (True, 204, None)
_RECEIVER_REFUSES = (False, 403, "HTTP 403: forbidden")
_real_sleep = asyncio.sleep


async def _setup(monkeypatch, factory):
    project_id = uuid4()
    async with factory() as db:
        db.add(Project(id=project_id, slug=f"p-{project_id.hex[:8]}", display_name="Hooks"))
        await db.flush()
        db.add(ProjectAgentConfig(
            project_id=project_id, enabled=True,
            webhook_url="https://receiver.example/hooks/tok-123",
            webhook_signing_secret=b"encrypted",
        ))
        await db.commit()

    async def tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    monkeypatch.setattr(dispatcher, "get_tenant_db", tenant_db)
    monkeypatch.setattr(dispatcher, "_decrypt_secret", lambda _b: "a-real-strong-secret-value")
    return project_id


def _dead_letters():
    return REGISTRY.get_sample_value("tessallite_webhook_dead_letters_total")


async def _rows(factory, project_id):
    async with factory() as db:
        result = await db.execute(
            select(AgentWebhookDlq).where(AgentWebhookDlq.project_id == project_id)
        )
        return result.scalars().all()


def _patch_backoff(monkeypatch, on_wait):
    """Replace only the dispatcher's back-off waits; zero-length sleeps used
    by the database driver keep their real behaviour."""
    async def fake_sleep(delay, *args, **kwargs):
        if delay:
            return await on_wait(delay)
        return await _real_sleep(delay, *args, **kwargs)

    monkeypatch.setattr(dispatcher.asyncio, "sleep", fake_sleep)


async def _with_factory(tenant_schema_pool, body):
    async with tenant_schema_pool.schema(_DB_URL, tables=_TABLES) as schema:
        engine = create_async_engine(
            _DB_URL, connect_args={"server_settings": {"search_path": schema}},
        )
        try:
            await body(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()


async def test_a_restart_during_the_backoff_leaves_the_event_undelivered_on_record(
    monkeypatch, tenant_schema_pool,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        monkeypatch.setattr(dispatcher, "_post_once", _async_return(_RECEIVER_DOWN))

        async def process_stops(_delay):
            raise asyncio.CancelledError()

        _patch_backoff(monkeypatch, process_stops)
        with pytest.raises(asyncio.CancelledError):
            await dispatcher.dispatch_event(
                "acme", project_id, "turn.completed", {"answer_text": "42"},
            )

        rows = await _rows(factory, project_id)
        assert len(rows) == 1, "the event awaiting its retry was lost with the process"
        row = rows[0]
        assert row.resolved_at is None
        assert row.event_type == "turn.completed"
        assert row.attempt_count == 1
        assert row.last_status_code == 503
        assert row.payload["payload"] == {"answer_text": "42"}
        assert row.target_host == "https://receiver.example"

    await _with_factory(tenant_schema_pool, body)


@pytest.mark.parametrize(
    "first_write_failure",
    [None, "ack-lost"],
    ids=["normal-commit", "lost-commit-ack"],
)
async def test_a_retry_that_succeeds_clears_the_undelivered_entry(
    monkeypatch, tenant_schema_pool, first_write_failure,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        before = _dead_letters()
        if first_write_failure is not None:
            _database_drops(monkeypatch, factory, first_write_failure)
        outcomes = iter([_RECEIVER_DOWN, (False, 502, "Bad gateway"), _RECEIVER_UP])
        posts = []

        async def post_once(*args):
            posts.append(args)
            return next(outcomes)

        monkeypatch.setattr(dispatcher, "_post_once", post_once)

        async def wait(delay):
            if delay not in dispatcher._BACKOFF_SCHEDULE_SEC:
                return
            # While the retry is pending the event is listed as undelivered.
            pending = await _rows(factory, project_id)
            assert len(pending) == 1 and pending[0].resolved_at is None

            assert pending[0].attempt_count == len(posts)
            assert pending[0].last_status_code == (503 if len(posts) == 1 else 502)
            assert _dead_letters() == before + 1

        _patch_backoff(monkeypatch, wait)
        await dispatcher.dispatch_event("acme", project_id, "turn.completed", {"k": "v"})

        assert len(posts) == 3
        assert _dead_letters() == before + 1
        rows = await _rows(factory, project_id)
        assert len(rows) == 1
        assert rows[0].resolved_at is not None, (
            "a delivered event must not stay in the undelivered list"
        )

    await _with_factory(tenant_schema_pool, body)


async def test_discarding_the_entry_during_the_backoff_stops_the_retries(
    monkeypatch, tenant_schema_pool,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        posts = []

        async def post_once(*args):
            posts.append(args)
            return _RECEIVER_DOWN

        monkeypatch.setattr(dispatcher, "_post_once", post_once)

        async def operator_discards(_delay):
            async with factory() as db:
                await db.execute(
                    delete(AgentWebhookDlq).where(AgentWebhookDlq.project_id == project_id)
                )
                await db.commit()

        _patch_backoff(monkeypatch, operator_discards)
        await dispatcher.dispatch_event("acme", project_id, "turn.completed", {"k": "v"})

        assert len(posts) == 1, "a discarded event was sent again"
        assert await _rows(factory, project_id) == []

    await _with_factory(tenant_schema_pool, body)


def _database_drops(monkeypatch, factory, *failures):
    """The next entry commits lose their connection, one per listed failure:
    ``before`` the transaction commits, ``after`` the ORM commit finishes, or
    ``ack-lost`` after the database commits and before SQLAlchemy emits
    ``after_commit``. ``None`` and later commits behave normally."""
    pending = list(failures)
    dialect = factory.kw["bind"].sync_engine.dialect

    async def tenant_db(_tenant_id):
        async with factory() as db:
            real_commit = db.commit

            async def commit():
                failure = pending.pop(0) if pending else None
                if failure == "before":
                    raise ConnectionError("database connection lost")
                if failure == "ack-lost":
                    real_do_commit = dialect.do_commit

                    def drop_ack(dbapi_connection):
                        dialect.do_commit = real_do_commit
                        real_do_commit(dbapi_connection)
                        raise ConnectionError("database connection lost")

                    dialect.do_commit = drop_ack
                    try:
                        await real_commit()
                    finally:
                        dialect.do_commit = real_do_commit
                    return
                await real_commit()
                if failure == "after":
                    raise ConnectionError("database connection lost")

            db.commit = commit
            yield db

    monkeypatch.setattr(dispatcher, "get_tenant_db", tenant_db)


def _calls_fail(monkeypatch, method, count):
    """The dispatcher's next ``count`` session calls of ``method`` (``get``
    reads an entry, ``flush`` sends an insert before its commit) lose their
    connection."""
    remaining = [count]
    sessions = dispatcher.get_tenant_db

    async def tenant_db(tenant_id):
        async with aclosing(sessions(tenant_id)) as inner:
            async for db in inner:
                real_call = getattr(db, method)

                async def call(*args, **kwargs):
                    if remaining[0]:
                        remaining[0] -= 1
                        raise ConnectionError("database connection lost")
                    return await real_call(*args, **kwargs)

                setattr(db, method, call)
                yield db

    monkeypatch.setattr(dispatcher, "get_tenant_db", tenant_db)


def _first_commit_lands_late(monkeypatch, factory, held):
    """The first entry commit loses its connection while its transaction
    stays open (kept in ``held``); it commits after the recovery has read the
    entry and before the recovery asks for that transaction's status."""
    first = [True]

    async def tenant_db(_tenant_id):
        if first[0]:
            first[0] = False
            db = factory()
            held.append(db)

            async def commit():
                await db.flush()
                raise ConnectionError("database connection lost")

            db.commit = commit
            yield db
            return
        async with factory() as db:
            real_execute = db.execute

            async def execute(statement, *args, **kwargs):
                if held and "pg_xact_status" in str(statement):
                    original = held.pop()
                    await type(original).commit(original)
                    await original.close()
                return await real_execute(statement, *args, **kwargs)

            db.execute = execute
            yield db

    monkeypatch.setattr(dispatcher, "get_tenant_db", tenant_db)


def _xact_status_unknown(monkeypatch, answered):
    """PostgreSQL answers the transaction status lookup with NULL, as it does
    once it no longer keeps that transaction's outcome; each such answer is
    noted in ``answered``."""
    sessions = dispatcher.get_tenant_db

    async def tenant_db(tenant_id):
        async with aclosing(sessions(tenant_id)) as inner:
            async for db in inner:
                real_execute = db.execute

                async def execute(statement, *args, **kwargs):
                    sql = str(statement)
                    if "pg_xact_status(x)" in sql:
                        answered.append(sql)
                        statement = text(sql.replace("pg_xact_status(x)", "CAST(NULL AS text)"))
                    return await real_execute(statement, *args, **kwargs)

                db.execute = execute
                yield db

    monkeypatch.setattr(dispatcher, "get_tenant_db", tenant_db)


def _abort_seen_then_id_lost(monkeypatch, seen):
    """Once the real status lookup answers ``aborted`` for a transaction
    (noted in ``seen``), the next new transaction id request loses its
    connection, and PostgreSQL no longer knows that first transaction's
    outcome; every other transaction keeps its real status."""
    sessions = dispatcher.get_tenant_db
    fail_next_id = [False]

    async def tenant_db(tenant_id):
        async with aclosing(sessions(tenant_id)) as inner:
            async for db in inner:
                real_execute = db.execute

                async def execute(statement, *args, **kwargs):
                    sql = str(statement)
                    if "pg_current_xact_id()" in sql and fail_next_id[0]:
                        fail_next_id[0] = False
                        raise ConnectionError("database connection lost")
                    if "pg_xact_status(x)" not in sql:
                        return await real_execute(statement, *args, **kwargs)
                    xid = args[0]["xid"]
                    if xid in seen:
                        statement = text(sql.replace("pg_xact_status(x)", "CAST(NULL AS text)"))
                        return await real_execute(statement, *args, **kwargs)
                    frozen = (await real_execute(statement, *args, **kwargs)).freeze()
                    if frozen().one()[0] == "aborted":
                        seen.append(xid)
                        fail_next_id[0] = True
                    return frozen()

                db.execute = execute
                yield db

    monkeypatch.setattr(dispatcher, "get_tenant_db", tenant_db)


def _tenant_removed(monkeypatch):
    """The tenant registry no longer has the tenant; the dispatcher opens its
    sessions through the real tenant-session authority."""
    class _Registry:
        async def execute(self, _statement):
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    @asynccontextmanager
    async def registry():
        yield _Registry()

    monkeypatch.setattr(db_session, "SystemSessionLocal", registry)
    monkeypatch.setattr(dispatcher, "get_tenant_db", db_session.get_tenant_db)


_OPERATOR = SimpleNamespace(tenant_id="acme", email="operator@example.com")


async def _operator_discards(monkeypatch, factory, project_id):
    """Discard the project's entry through the Discard endpoint; later
    endpoint calls in the test use the same database."""
    async def tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    (row,) = await _rows(factory, project_id)
    monkeypatch.setattr(webhooks_api, "get_tenant_db", tenant_db)
    await webhooks_api.discard_dlq(project_id, row.id, current_user=_OPERATOR)
    return row.id


async def _no_wait(_delay):
    return None


@pytest.mark.parametrize(
    "failures",
    [("before",), ("after",), ("ack-lost",), ("before",) * 6],
    ids=[
        "lost-before-commit",
        "lost-after-commit",
        "lost-commit-ack",
        "outage-outlasting-the-short-waits",
    ],
)
async def test_a_failed_entry_write_is_recovered_before_the_backoff(
    monkeypatch, tenant_schema_pool, failures,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        before = _dead_letters()
        _database_drops(monkeypatch, factory, *failures)
        posts = []

        async def post_once(*args):
            posts.append(args)
            return _RECEIVER_DOWN

        monkeypatch.setattr(dispatcher, "_post_once", post_once)

        async def wait(delay):
            if delay in dispatcher._BACKOFF_SCHEDULE_SEC:
                raise asyncio.CancelledError()  # the process stops here

        _patch_backoff(monkeypatch, wait)
        with pytest.raises(asyncio.CancelledError):
            await dispatcher.dispatch_event(
                "acme", project_id, "turn.completed", {"answer_text": "42"},
            )

        assert len(posts) == 1, "recovering the database write sent the webhook again"
        rows = await _rows(factory, project_id)
        assert len(rows) == 1, "the retry wait began without exactly one entry on record"
        assert _dead_letters() == before + 1
        row = rows[0]
        assert row.resolved_at is None
        assert row.attempt_count == 1
        assert row.last_status_code == 503
        assert row.payload["payload"] == {"answer_text": "42"}

    await _with_factory(tenant_schema_pool, body)


async def test_a_known_failed_entry_write_stays_recoverable_once_its_outcome_is_forgotten(
    monkeypatch, tenant_schema_pool,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        _database_drops(monkeypatch, factory, "before")
        seen = []
        _abort_seen_then_id_lost(monkeypatch, seen)
        posts = []

        async def post_once(*args):
            posts.append(args)
            return _RECEIVER_DOWN

        monkeypatch.setattr(dispatcher, "_post_once", post_once)

        async def wait(delay):
            if delay in dispatcher._BACKOFF_SCHEDULE_SEC:
                raise asyncio.CancelledError()  # the process stops here

        _patch_backoff(monkeypatch, wait)
        with pytest.raises(asyncio.CancelledError):
            await dispatcher.dispatch_event(
                "acme", project_id, "turn.completed", {"answer_text": "42"},
            )

        assert len(seen) == 1, "the first write was not seen to abort"
        assert len(posts) == 1, "recovering the database write sent the webhook again"
        rows = await _rows(factory, project_id)
        assert len(rows) == 1, "a write known to have failed was not recovered"
        row = rows[0]
        assert row.resolved_at is None
        assert row.attempt_count == 1
        assert row.last_status_code == 503
        assert row.payload["payload"] == {"answer_text": "42"}

    await _with_factory(tenant_schema_pool, body)


async def test_an_entry_insert_that_fails_before_its_commit_is_made_again_once_its_outcome_is_forgotten(
    monkeypatch, tenant_schema_pool,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        _calls_fail(monkeypatch, "flush", 1)
        _xact_status_unknown(monkeypatch, [])
        posts = []
        on_record_at_backoff = []

        async def post_once(*args):
            posts.append(args)
            return _RECEIVER_DOWN

        monkeypatch.setattr(dispatcher, "_post_once", post_once)

        async def wait(delay):
            if delay in dispatcher._BACKOFF_SCHEDULE_SEC:
                on_record_at_backoff.append(len(await _rows(factory, project_id)))
                raise asyncio.CancelledError()  # the process stops here

        _patch_backoff(monkeypatch, wait)
        with pytest.raises(asyncio.CancelledError):
            await dispatcher.dispatch_event(
                "acme", project_id, "turn.completed", {"answer_text": "42"},
            )

        assert len(posts) == 1, "recovering the database write sent the webhook again"
        assert on_record_at_backoff == [1], "the retry wait began before the entry was recorded"
        rows = await _rows(factory, project_id)
        assert len(rows) == 1, "an insert that never reached its commit was not made again"
        assert rows[0].resolved_at is None
        assert rows[0].attempt_count == 1
        assert rows[0].payload["payload"] == {"answer_text": "42"}

    await _with_factory(tenant_schema_pool, body)


async def test_a_final_failure_is_recorded_after_an_outage_outlasting_the_short_waits(
    monkeypatch, tenant_schema_pool,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        outcomes = iter([_RECEIVER_DOWN, _RECEIVER_REFUSES])
        posts = []

        async def post_once(*args):
            posts.append(args)
            return next(outcomes)

        monkeypatch.setattr(dispatcher, "_post_once", post_once)

        async def wait(delay):
            if delay in dispatcher._BACKOFF_SCHEDULE_SEC:
                # The next commits are the update after the 403.
                _database_drops(monkeypatch, factory, *("before",) * 6)

        _patch_backoff(monkeypatch, wait)
        await dispatcher.dispatch_event("acme", project_id, "turn.completed", {"k": "v"})

        assert len(posts) == 2, "recovering the database write sent the webhook again"
        rows = await _rows(factory, project_id)
        assert len(rows) == 1 and rows[0].resolved_at is None
        assert rows[0].attempt_count == 2, "the entry kept an earlier attempt count"
        assert rows[0].last_status_code == 403, "the entry kept an earlier failure"
        assert rows[0].last_error == _RECEIVER_REFUSES[2]

    await _with_factory(tenant_schema_pool, body)


async def test_a_failed_resolution_write_is_recovered_without_sending_again(
    monkeypatch, tenant_schema_pool,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        outcomes = iter([_RECEIVER_DOWN, _RECEIVER_UP])
        posts = []

        async def post_once(*args):
            posts.append(args)
            return next(outcomes)

        monkeypatch.setattr(dispatcher, "_post_once", post_once)

        async def wait(delay):
            if delay in dispatcher._BACKOFF_SCHEDULE_SEC:
                # The next commits are the resolution after the 204; the
                # outage outlasts the short recovery waits.
                _database_drops(monkeypatch, factory, *("before",) * 6)

        _patch_backoff(monkeypatch, wait)
        await dispatcher.dispatch_event("acme", project_id, "turn.completed", {"k": "v"})

        assert len(posts) == 2, "a delivered event was sent again"
        rows = await _rows(factory, project_id)
        assert len(rows) == 1
        assert rows[0].resolved_at is not None, (
            "a delivered event stayed in the undelivered list"
        )

    await _with_factory(tenant_schema_pool, body)


@pytest.mark.parametrize(
    ("discard_on_attempt", "outcome", "expected_posts"),
    [
        (2, _RECEIVER_REFUSES, 2),
        (2, _RECEIVER_DOWN, 2),
        (4, _RECEIVER_DOWN, 4),
    ],
    ids=["refused", "retryable", "last-attempt"],
)
async def test_an_entry_discarded_during_an_attempt_is_not_recreated(
    monkeypatch, tenant_schema_pool, discard_on_attempt, outcome, expected_posts,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        posts = []

        async def post_once(*args):
            posts.append(args)
            if len(posts) < discard_on_attempt:
                return _RECEIVER_DOWN
            async with factory() as db:
                await db.execute(
                    delete(AgentWebhookDlq).where(AgentWebhookDlq.project_id == project_id)
                )
                await db.commit()
            return outcome

        monkeypatch.setattr(dispatcher, "_post_once", post_once)
        _patch_backoff(monkeypatch, _no_wait)
        await dispatcher.dispatch_event("acme", project_id, "turn.completed", {"k": "v"})

        assert len(posts) == expected_posts, "a discarded event was sent again"
        assert await _rows(factory, project_id) == [], "a discarded event reappeared"

    await _with_factory(tenant_schema_pool, body)


async def test_an_entry_resolved_during_an_attempt_keeps_its_resolution(
    monkeypatch, tenant_schema_pool,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        posts = []

        async def post_once(*args):
            posts.append(args)
            if len(posts) == 2:
                async with factory() as db:
                    await db.execute(
                        update(AgentWebhookDlq)
                        .where(AgentWebhookDlq.project_id == project_id)
                        .values(resolved_at=func.now())
                    )
                    await db.commit()
            return _RECEIVER_DOWN

        monkeypatch.setattr(dispatcher, "_post_once", post_once)
        _patch_backoff(monkeypatch, _no_wait)
        await dispatcher.dispatch_event("acme", project_id, "turn.completed", {"k": "v"})

        assert len(posts) == 2, "a resolved event was sent again"
        rows = await _rows(factory, project_id)
        assert len(rows) == 1
        assert rows[0].resolved_at is not None
        assert rows[0].attempt_count == 1, "a late failure overwrote the resolved entry"

    await _with_factory(tenant_schema_pool, body)


@pytest.mark.parametrize(
    "outcome", [_RECEIVER_DOWN, _RECEIVER_REFUSES], ids=["retryable", "refused"],
)
async def test_an_entry_discarded_while_its_unconfirmed_first_write_is_recovered_stays_discarded(
    monkeypatch, tenant_schema_pool, outcome,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        before = _dead_letters()
        # The first entry write commits; its acknowledgement is lost.
        _database_drops(monkeypatch, factory, "ack-lost")
        posts = []
        backoff_waits = []

        async def post_once(*args):
            posts.append(args)
            return outcome

        async def wait(delay):
            if delay in dispatcher._BACKOFF_SCHEDULE_SEC:
                backoff_waits.append(delay)
            elif delay == dispatcher._DLQ_WRITE_RETRY_SEC[0]:
                # The committed entry is listed; the operator discards it
                # before the dispatcher recovers its write.
                await _operator_discards(monkeypatch, factory, project_id)

        monkeypatch.setattr(dispatcher, "_post_once", post_once)
        _patch_backoff(monkeypatch, wait)
        await dispatcher.dispatch_event("acme", project_id, "turn.completed", {"k": "v"})

        assert await _rows(factory, project_id) == [], "a discarded event was recreated"
        assert len(posts) == 1, "a discarded event was sent again"
        assert backoff_waits == []
        assert _dead_letters() == before + 1

    await _with_factory(tenant_schema_pool, body)


async def test_an_entry_resolved_while_its_unconfirmed_first_write_is_recovered_counts_once(
    monkeypatch, tenant_schema_pool,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        before = _dead_letters()
        _database_drops(monkeypatch, factory, "ack-lost")
        posts = []
        backoff_waits = []

        async def post_once(*args):
            posts.append(args)
            return _RECEIVER_DOWN

        async def wait(delay):
            if delay in dispatcher._BACKOFF_SCHEDULE_SEC:
                backoff_waits.append(delay)
            elif delay == dispatcher._DLQ_WRITE_RETRY_SEC[0]:
                async with factory() as db:
                    await db.execute(
                        update(AgentWebhookDlq)
                        .where(AgentWebhookDlq.project_id == project_id)
                        .values(resolved_at=func.now())
                    )
                    await db.commit()

        monkeypatch.setattr(dispatcher, "_post_once", post_once)
        _patch_backoff(monkeypatch, wait)
        await dispatcher.dispatch_event("acme", project_id, "turn.completed", {"k": "v"})

        rows = await _rows(factory, project_id)
        assert len(rows) == 1 and rows[0].resolved_at is not None
        assert len(posts) == 1, "a resolved event was sent again"
        assert backoff_waits == []
        assert _dead_letters() == before + 1

    await _with_factory(tenant_schema_pool, body)


@pytest.mark.parametrize(
    "outcome", [_RECEIVER_DOWN, _RECEIVER_REFUSES], ids=["retryable", "refused"],
)
async def test_a_discarded_entry_whose_first_write_outcome_is_no_longer_known_is_not_recreated(
    monkeypatch, tenant_schema_pool, caplog, outcome,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        before = _dead_letters()
        # The first entry write commits; its acknowledgement is lost.
        _database_drops(monkeypatch, factory, "ack-lost")
        posts = []
        waits = []
        discarded = []
        unknown_answers = []

        async def post_once(*args):
            posts.append(args)
            return outcome

        async def wait(delay):
            waits.append(delay)
            if len(waits) == 1:
                discarded.append(await _operator_discards(monkeypatch, factory, project_id))
                _xact_status_unknown(monkeypatch, unknown_answers)

        monkeypatch.setattr(dispatcher, "_post_once", post_once)
        _patch_backoff(monkeypatch, wait)
        caplog.set_level(logging.ERROR, logger=dispatcher.logger.name)
        await dispatcher.dispatch_event(
            "acme", project_id, "turn.completed", {"answer_text": "private-answer-42"},
        )

        assert len(unknown_answers) == 1, "the transaction status was not looked up"
        assert await _rows(factory, project_id) == [], "a discarded event was recreated"
        assert await webhooks_api.list_dlq(project_id, current_user=_OPERATOR) == []
        with pytest.raises(HTTPException) as refused:
            await webhooks_api.retry_dlq(project_id, discarded[0], current_user=_OPERATOR)
        assert refused.value.status_code == 404
        assert len(posts) == 1, "a discarded event was sent again"
        assert waits == [dispatcher._DLQ_WRITE_RETRY_SEC[0]], (
            "the dispatcher kept waiting on an entry it cannot settle"
        )
        assert _dead_letters() == before
        logged = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert any(str(discarded[0]) in message for message in logged), (
            "the unsettled event was not logged for the operator"
        )
        assert not any(
            "private-answer-42" in message or "tok-123" in message for message in logged
        )

    await _with_factory(tenant_schema_pool, body)


@pytest.mark.parametrize("first_write", [True, False], ids=["first-insert", "later-update"])
async def test_recovering_a_failed_write_keeps_a_manual_retrys_newer_outcome(
    monkeypatch, tenant_schema_pool, first_write,
):
    """Preserve a newer manual outcome across database recovery (Bug-17710)."""
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        if first_write:
            _database_drops(monkeypatch, factory, "after")
        else:
            _database_drops(monkeypatch, factory, None, "before")
        monkeypatch.setattr(webhooks_api, "get_tenant_db", dispatcher.get_tenant_db)
        manual_dispatches = []
        monkeypatch.setattr(conversations, "_spawn_background", manual_dispatches.append)

        manual_failure = (False, 422, "HTTP 422: receiver rejected the event")
        outcomes = [_RECEIVER_DOWN, manual_failure]
        if not first_write:
            outcomes.insert(1, _RECEIVER_REFUSES)
        pending_outcomes = iter(outcomes)
        posts = []
        clock = datetime.now(timezone.utc)
        monkeypatch.setattr(dispatcher, "datetime", SimpleNamespace(now=lambda _tz: clock))
        original_id = manual_attempted_at = None

        async def post_once(*args):
            nonlocal clock
            clock += timedelta(seconds=1)
            posts.append(args)
            return next(pending_outcomes)

        async def wait(delay):
            nonlocal original_id, manual_attempted_at, clock
            if delay == dispatcher._DLQ_WRITE_RETRY_SEC[0]:
                # The failed transaction has released its session. Complete
                # the operator's retry before the automatic write resumes.
                (row,) = await _rows(factory, project_id)
                assert row.last_status_code == _RECEIVER_DOWN[1]
                original_id = row.id
                await webhooks_api.retry_dlq(project_id, original_id, current_user=_OPERATOR)
                await manual_dispatches.pop()
                (retried,) = await _rows(factory, project_id)
                manual_attempted_at = retried.last_attempted_at
                assert manual_attempted_at == clock
                clock += timedelta(seconds=1)
            elif first_write and delay in dispatcher._BACKOFF_SCHEDULE_SEC:
                raise asyncio.CancelledError()  # the process stops here

        monkeypatch.setattr(dispatcher, "_post_once", post_once)
        _patch_backoff(monkeypatch, wait)
        if first_write:
            with pytest.raises(asyncio.CancelledError):
                await dispatcher.dispatch_event("acme", project_id, "turn.completed", {"k": "v"})
        else:
            await dispatcher.dispatch_event("acme", project_id, "turn.completed", {"k": "v"})

        assert len(posts) == len(outcomes)
        (row,) = await _rows(factory, project_id)
        assert row.id == original_id and row.resolved_at is None
        assert row.attempt_count == 1
        assert (row.last_status_code, row.last_error) == manual_failure[1:]
        assert row.last_attempted_at == manual_attempted_at
        (listed,) = await webhooks_api.list_dlq(project_id, current_user=_OPERATOR)
        assert listed.id == row.id
        assert (listed.last_status_code, listed.last_error) == manual_failure[1:]
        assert listed.last_attempted_at == manual_attempted_at

    await _with_factory(tenant_schema_pool, body)


async def test_a_first_write_that_commits_while_its_recovery_reads_keeps_its_retries(
    monkeypatch, tenant_schema_pool,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        before = _dead_letters()
        held = []
        _first_commit_lands_late(monkeypatch, factory, held)
        outcomes = iter([_RECEIVER_DOWN, _RECEIVER_UP])
        posts = []

        async def post_once(*args):
            posts.append(args)
            return next(outcomes)

        monkeypatch.setattr(dispatcher, "_post_once", post_once)
        _patch_backoff(monkeypatch, _no_wait)
        try:
            await dispatcher.dispatch_event("acme", project_id, "turn.completed", {"k": "v"})
        finally:
            for session in held:
                await session.close()

        assert len(posts) == 2, "the automatic retry stopped although nobody discarded the entry"
        rows = await _rows(factory, project_id)
        assert len(rows) == 1, "the entry was lost or inserted twice"
        assert rows[0].resolved_at is not None
        assert rows[0].attempt_count == 1
        assert _dead_letters() == before + 1

    await _with_factory(tenant_schema_pool, body)


@pytest.mark.parametrize(
    ("first_write_fails", "first_wait"),
    [(True, dispatcher._DLQ_WRITE_RETRY_SEC[0]), (False, dispatcher._BACKOFF_SCHEDULE_SEC[0])],
    ids=["recording-the-entry", "admitting-the-retry"],
)
async def test_recovery_ends_when_the_tenant_is_removed(
    monkeypatch, tenant_schema_pool, first_write_fails, first_wait,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        if first_write_fails:
            _database_drops(monkeypatch, factory, "before")
        posts = []
        waits = []

        async def post_once(*args):
            posts.append(args)
            return _RECEIVER_DOWN

        async def wait(delay):
            waits.append(delay)
            if len(waits) > 1:
                raise AssertionError("recovery kept trying after the tenant was removed")
            _tenant_removed(monkeypatch)

        monkeypatch.setattr(dispatcher, "_post_once", post_once)
        _patch_backoff(monkeypatch, wait)
        await dispatcher.dispatch_event("acme", project_id, "turn.completed", {"k": "v"})

        assert len(posts) == 1, "an event of a removed tenant was sent again"
        assert waits == [first_wait]

    await _with_factory(tenant_schema_pool, body)


async def test_an_entry_discarded_during_the_backoff_is_not_sent_when_its_read_fails(
    monkeypatch, tenant_schema_pool,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        posts = []

        async def post_once(*args):
            posts.append(args)
            return _RECEIVER_DOWN

        async def wait(delay):
            if delay in dispatcher._BACKOFF_SCHEDULE_SEC and len(posts) == 1:
                async with factory() as db:
                    await db.execute(
                        delete(AgentWebhookDlq).where(AgentWebhookDlq.project_id == project_id)
                    )
                    await db.commit()
                _calls_fail(monkeypatch, "get", 1)

        monkeypatch.setattr(dispatcher, "_post_once", post_once)
        _patch_backoff(monkeypatch, wait)
        await dispatcher.dispatch_event("acme", project_id, "turn.completed", {"k": "v"})

        assert len(posts) == 1, "a discarded event was sent on an unread entry"
        assert await _rows(factory, project_id) == []

    await _with_factory(tenant_schema_pool, body)


@pytest.mark.parametrize(
    ("pending", "failed_reads"),
    [(False, 0), (False, 1), (True, 1)],
    ids=["discarded", "discarded-first-read-fails", "pending-first-read-fails"],
)
async def test_a_manual_retry_is_sent_only_for_a_pending_entry(
    monkeypatch, tenant_schema_pool, pending, failed_reads,
):
    async def body(factory):
        project_id = await _setup(monkeypatch, factory)
        dlq_id = uuid4()
        if pending:
            async with factory() as db:
                db.add(AgentWebhookDlq(
                    id=dlq_id, project_id=project_id, event_type="turn.completed",
                    target_host="https://receiver.example",
                    payload={"event_type": "turn.completed", "payload": {"k": "v"}},
                    attempt_count=4, last_status_code=503, last_error="HTTP 503",
                ))
                await db.commit()
        posts = []

        async def post_once(*args):
            posts.append(args)
            return _RECEIVER_UP

        monkeypatch.setattr(dispatcher, "_post_once", post_once)
        _calls_fail(monkeypatch, "get", failed_reads)
        _patch_backoff(monkeypatch, _no_wait)
        await dispatcher.dispatch_event(
            "acme", project_id, "turn.completed", {"k": "v"}, source_dlq_id=dlq_id,
        )

        rows = await _rows(factory, project_id)
        if pending:
            assert len(posts) == 1
            assert len(rows) == 1 and rows[0].resolved_at is not None
        else:
            assert posts == [], "a discarded entry was sent by its queued retry"
            assert rows == []

    await _with_factory(tenant_schema_pool, body)


def _async_return(value):
    async def _fn(*_args, **_kwargs):
        return value
    return _fn


@pytest.mark.parametrize("outage", [False, True])
async def test_busy_conversation_and_stream_share_one_connection(
    monkeypatch, tenant_schema_pool, outage, caplog,
):
    from unittest.mock import AsyncMock
    from shared.db.models import AgentConversation, AgentTurn
    from src.auth.middleware import CurrentUser
    from src.judge.judge import JudgeOutcome
    from src.pipeline import TurnOutcome

    tables = (*_TABLES, "agent_turns")
    async with tenant_schema_pool.schema(_DB_URL, tables=tables) as schema:
        engine = create_async_engine(
            _DB_URL, connect_args={"server_settings": {"search_path": schema}},
            pool_size=1, max_overflow=0, pool_timeout=1,
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        resume = asyncio.Event()
        try:
            project = await _setup(monkeypatch, factory)
            async with factory() as db:
                await db.execute(update(ProjectAgentConfig).values(judge_mode="async"))
                await db.commit()
            monkeypatch.setattr(conversations, "get_tenant_db", dispatcher.get_tenant_db)
            monkeypatch.setattr(conversations, "require_project_chat_access", AsyncMock())
            monkeypatch.setattr(conversations, "validate_model_personas", AsyncMock())
            monkeypatch.setattr(conversations.get_settings(), "BACKGROUND_TASK_MAX_ENTRIES", 1)
            post = AsyncMock(return_value=_RECEIVER_UP)
            monkeypatch.setattr(dispatcher, "_post_once", post)
            user = CurrentUser(user_id="staff@example.com", email="staff@example.com",
                               tenant_id="acme", role="tenant_admin")

            async def create():
                return await conversations.create_conversation(
                    project, conversations.ConversationCreate(), current_user=user,
                )

            with conversations._admission.reserve() as occupied:
                assert occupied
                if outage:
                    waiting = asyncio.Event()
                    failures = len(dispatcher._DLQ_WRITE_RETRY_SEC) + 1
                    _database_drops(monkeypatch, factory, *(["before"] * failures))

                    async def wait(delay):
                        if delay == dispatcher._DLQ_RECOVERY_SEC:
                            waiting.set()
                            await resume.wait()

                    _patch_backoff(monkeypatch, wait)
                    results = await asyncio.wait_for(asyncio.gather(
                        *(create() for _ in range(4)), return_exceptions=True,
                    ), 5)
                    await asyncio.wait_for(waiting.wait(), 2)
                    assert sorted(r.status_code for r in results if isinstance(r, HTTPException)) == [429] * 3
                    conv, = [r for r in results if isinstance(r, conversations.ConversationResponse)]
                    async with factory() as db:
                        assert await db.scalar(select(func.count()).select_from(AgentConversation)) == 1
                    assert await _rows(factory, project) == []
                    resume.set()
                    await asyncio.gather(*conversations._deferred_saves)
                else:
                    conv = await create()

            entry, = await _rows(factory, project)
            assert (entry.event_type, entry.conversation_id, entry.attempt_count) == (
                "conversation.started", conv.id, 0,
            )
            post.assert_not_awaited()
            if outage:
                return

            monkeypatch.setattr(conversations, "run_turn", AsyncMock(return_value=TurnOutcome(
                answer_text="available", status="ok", plan=None, semantic_query=None,
                routed_sql=None, route=None, rows_returned=1, guardrail_actions=[],
            )))
            monkeypatch.setattr(conversations, "reconcile_budget_reservation", AsyncMock())

            async def prompt(db, *args, **kwargs):
                await db.execute(select(Project.id))
                return SimpleNamespace(system="private prompt", system_sections=[],
                                       grounding_matches=None, date_anchor=None)

            monkeypatch.setattr("src.prompt.assembler.assemble_prompt", prompt)
            monkeypatch.setattr(conversations, "run_judge", AsyncMock(
                return_value=JudgeOutcome("pass", "private reasoning", {}),
            ))
            caplog.set_level(logging.INFO, logger=conversations.__name__)
            response = await conversations.send_message_stream(
                project, conv.id, conversations.MessageSend(text="question"),
                current_user=user, idempotency_key="send",
            )
            frames = "".join([frame async for frame in response.body_iterator])
            assert "turn.completed" in frames and "available" in frames
            async with factory() as db:
                turn = (await db.execute(select(AgentTurn))).scalar_one()
                assert (turn.status, turn.judge_verdict) == ("ok", "pass")
            reports = [r.getMessage() for r in caplog.records if "Agent async judge" in r.getMessage()]
            assert reports == [
                f"Agent async judge {state} tenant=acme project={project} turn={turn.id}"
                for state in ("pending", "committed")
            ]
            rows = await _rows(factory, project)
            assert sorted((r.event_type, r.attempt_count) for r in rows) == [
                ("conversation.started", 0), ("turn.completed", 0),
            ]
            post.assert_not_awaited()
        finally:
            resume.set()
            await asyncio.gather(*conversations._deferred_saves)
            await engine.dispose()


def _webhook_logs(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Agent webhook ")]


def _intent_id(message: str) -> str:
    return message.split("id=")[1].split()[0]


@pytest.mark.parametrize(
    "scenario",
    ["committed_interrupt", "aborted", "normal_subscribed", "unsubscribed"],
)
async def test_feedback_notification_intent_across_commit_and_subscription_outcomes(
    monkeypatch, tenant_schema_pool, scenario, caplog,
):
    from unittest.mock import AsyncMock
    from shared.db.models import AgentConversation, AgentTurn
    from src.auth.middleware import CurrentUser

    tables = (*_TABLES, "agent_turns")
    async with tenant_schema_pool.schema(_DB_URL, tables=tables) as schema:
        engine = create_async_engine(
            _DB_URL, connect_args={"server_settings": {"search_path": schema}},
            pool_size=1, max_overflow=0, pool_timeout=1,
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            project = await _setup(monkeypatch, factory)
            filters = ["conversation.started"] if scenario == "unsubscribed" else ["turn.feedback"]
            user = CurrentUser(
                user_id="staff@example.com", email="staff@example.com",
                tenant_id="acme", role="tenant_admin",
            )
            async with factory() as db:
                await db.execute(
                    update(ProjectAgentConfig)
                    .where(ProjectAgentConfig.project_id == project)
                    .values(webhook_event_filters=filters)
                )
                conv = AgentConversation(
                    project_id=project, caller_kind="tenant_user", caller_ref=str(user.user_id),
                )
                db.add(conv)
                await db.flush()
                turn = AgentTurn(
                    conversation_id=conv.id, turn_index=0, user_message="Revenue?",
                    answer_text="available", status="ok",
                )
                db.add(turn)
                await db.commit()
                conv_id, turn_id = conv.id, turn.id

            injected = False

            async def tenant_db(_tenant_id):
                nonlocal injected
                async with factory() as db:
                    if not injected and scenario in ("committed_interrupt", "aborted"):
                        injected = True
                        real_commit = db.commit

                        async def commit_then_interrupt():
                            if scenario == "committed_interrupt":
                                await real_commit()
                            raise asyncio.CancelledError()

                        db.commit = commit_then_interrupt
                    yield db

            monkeypatch.setattr(conversations, "get_tenant_db", tenant_db)
            monkeypatch.setattr(conversations, "require_project_chat_access", AsyncMock())
            post = AsyncMock(return_value=_RECEIVER_UP)
            monkeypatch.setattr(dispatcher, "_post_once", post)
            caplog.set_level(logging.INFO, logger=conversations.__name__)
            comment_sentinel = "CONFIDENTIAL_FEEDBACK_COMMENT_7741"
            body = conversations.FeedbackBody(vote="up", comment=comment_sentinel)

            if scenario in ("committed_interrupt", "aborted"):
                with pytest.raises(asyncio.CancelledError):
                    await conversations.submit_feedback(
                        project, conv_id, turn_id, body, current_user=user,
                    )
            else:
                await conversations.submit_feedback(
                    project, conv_id, turn_id, body, current_user=user,
                )
                if conversations._background_tasks:
                    await asyncio.gather(*list(conversations._background_tasks))

            async with factory() as db:
                stored = await db.get(AgentTurn, turn_id)
            if scenario == "aborted":
                assert stored.user_feedback is None
            else:
                assert stored.user_feedback is not None
                assert stored.user_feedback["vote"] == "up"

            assert await _rows(factory, project) == []
            assert len(conversations._webhook_owners) == 0
            logs = _webhook_logs(caplog)
            pending = [m for m in logs if m.startswith("Agent webhook pending ")]
            assert len(pending) == 1, logs
            ref = _intent_id(pending[0])
            assert pending[0] == (
                f"Agent webhook pending id={ref} project={project} event=turn.feedback "
                f"tenant=acme conversation={conv_id} turn={turn_id} candidate=true"
            )
            if scenario == "committed_interrupt":
                assert logs == [pending[0]]
                post.assert_not_awaited()
            elif scenario == "aborted":
                assert logs == [pending[0], f"Agent webhook source-aborted id={ref}"]
                post.assert_not_awaited()
            elif scenario == "normal_subscribed":
                assert logs == [pending[0], f"Agent webhook dispatch ended id={ref}"]
                post.assert_awaited_once()
            else:
                assert logs == [pending[0], f"Agent webhook skipped id={ref}"]
                post.assert_not_awaited()

            all_logs = "\n".join(r.getMessage() for r in caplog.records)
            for sensitive in (comment_sentinel, "receiver.example", "tok-123", "a-real-strong-secret-value"):
                assert sensitive not in all_logs
        finally:
            if conversations._background_tasks:
                await asyncio.gather(*list(conversations._background_tasks), return_exceptions=True)
            await engine.dispose()


@pytest.mark.parametrize(
    "scenario",
    ["committed_interrupt", "aborted", "busy_overflow_retry_and_discard"],
)
async def test_conversation_notification_intent_and_zero_attempt_overflow_controls(
    monkeypatch, tenant_schema_pool, scenario, caplog,
):
    from unittest.mock import AsyncMock
    from shared.db.models import AgentConversation
    from src.auth.middleware import CurrentUser

    tables = (*_TABLES, "agent_turns")
    async with tenant_schema_pool.schema(_DB_URL, tables=tables) as schema:
        engine = create_async_engine(
            _DB_URL, connect_args={"server_settings": {"search_path": schema}},
            pool_size=1, max_overflow=0, pool_timeout=1,
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            project = await _setup(monkeypatch, factory)
            user = CurrentUser(
                user_id="staff@example.com", email="staff@example.com",
                tenant_id="acme", role="tenant_admin",
            )
            injected = False

            async def tenant_db(_tenant_id):
                nonlocal injected
                async with factory() as db:
                    if not injected and scenario in ("committed_interrupt", "aborted"):
                        injected = True
                        real_commit = db.commit

                        async def commit_then_interrupt():
                            if scenario == "committed_interrupt":
                                await real_commit()
                            raise asyncio.CancelledError()

                        db.commit = commit_then_interrupt
                    yield db

            monkeypatch.setattr(conversations, "get_tenant_db", tenant_db)
            monkeypatch.setattr(webhooks_api, "get_tenant_db", dispatcher.get_tenant_db)
            monkeypatch.setattr(conversations, "require_project_chat_access", AsyncMock())
            monkeypatch.setattr(conversations, "validate_model_personas", AsyncMock())
            monkeypatch.setattr(conversations.get_settings(), "BACKGROUND_TASK_MAX_ENTRIES", 1)
            post = AsyncMock(return_value=_RECEIVER_DOWN)
            monkeypatch.setattr(dispatcher, "_post_once", post)
            _patch_backoff(monkeypatch, lambda _delay: _real_sleep(0))
            caplog.set_level(logging.INFO, logger=conversations.__name__)

            with conversations._admission.reserve() as occupied:
                assert occupied
                if scenario in ("committed_interrupt", "aborted"):
                    with pytest.raises(asyncio.CancelledError):
                        await conversations.create_conversation(
                            project, conversations.ConversationCreate(), current_user=user,
                        )
                else:
                    created = await conversations.create_conversation(
                        project, conversations.ConversationCreate(), current_user=user,
                    )

            async with factory() as db:
                convs = (await db.scalars(select(AgentConversation))).all()

            logs = _webhook_logs(caplog)
            pending = [m for m in logs if m.startswith("Agent webhook pending ")]
            assert len(pending) == 1, logs
            ref = _intent_id(pending[0])

            if scenario == "committed_interrupt":
                assert len(convs) == 1
                assert await _rows(factory, project) == []
                assert pending[0] == (
                    f"Agent webhook pending id={ref} project={project} event=conversation.started "
                    f"tenant=acme conversation={convs[0].id} candidate=true"
                )
                assert logs == [pending[0]]
                post.assert_not_awaited()
            elif scenario == "aborted":
                assert convs == []
                assert await _rows(factory, project) == []
                assert logs == [pending[0], f"Agent webhook source-aborted id={ref}"]
                post.assert_not_awaited()
            else:
                assert len(convs) == 1 and convs[0].id == created.id
                entry, = await _rows(factory, project)
                assert (str(entry.id), entry.event_type, entry.conversation_id, entry.attempt_count) == (
                    ref, "conversation.started", created.id, 0,
                )
                assert logs == [pending[0], f"Agent webhook dispatch ended id={ref}"]
                post.assert_not_awaited()

                # Zero-attempt overflow entry stays manually retryable and permanent discard holds.
                retry_post = AsyncMock(return_value=_RECEIVER_REFUSES)
                monkeypatch.setattr(dispatcher, "_post_once", retry_post)
                await webhooks_api.retry_dlq(project, entry.id, current_user=user)
                await asyncio.gather(*list(conversations._background_tasks))
                retry_post.assert_awaited_once()
                retried, = await _rows(factory, project)
                assert retried.id == entry.id and retried.attempt_count == 1 and retried.resolved_at is None

                await webhooks_api.discard_dlq(project, entry.id, current_user=user)
                assert await _rows(factory, project) == []
                with pytest.raises(HTTPException) as gone:
                    await webhooks_api.retry_dlq(project, entry.id, current_user=user)
                assert gone.value.status_code == 404
                # Bug-13816: who acted is on record; the event's content is not.
                await webhooks_api.rotate_signing_secret(project, current_user=user)
                async with factory() as db:
                    audit = (await db.scalars(select(AuditEvent).order_by(AuditEvent.timestamp))).all()
                detail = {"project_id": str(project), "event_type": "conversation.started"}
                assert [(row.action, row.actor_email, row.detail) for row in audit] == [
                    ("webhook.dlq_retry", user.email, {**detail, "attempts": 0}),
                    ("webhook.dlq_delete", user.email, {**detail, "attempts": 1}),
                    ("webhook.secret_rotated", user.email, audit[-1].detail),
                ]
        finally:
            if conversations._background_tasks:
                await asyncio.gather(*list(conversations._background_tasks), return_exceptions=True)
            if conversations._deferred_saves:
                await asyncio.gather(*list(conversations._deferred_saves), return_exceptions=True)
            await engine.dispose()
