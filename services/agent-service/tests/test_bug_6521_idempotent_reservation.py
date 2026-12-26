"""Bug-6521 — streaming-retry idempotency: turn-reservation dedup.

A retried stream/sync POST carrying the same Idempotency-Key must NOT reserve
(and therefore must not execute) a second turn. These tests exercise
``_reserve_turn`` directly against a controllable fake session.

One key runs one turn: ONE durable turn row per ``(conversation_id,
idempotency_key)``, and the loser of a concurrent same-key race does not run
the turn again. ``test_concurrent_same_key_race_loser_neither_inserts_nor_runs_the_turn``
pins this on the race-loser path; ``tests/integration/test_turn_lifecycle_db.py``
runs the race and the unique-index collision on real PostgreSQL.

The real-PostgreSQL cases at the end cover Bug-17508 (every process allowed to
complete a keyed turn is visible to restart recovery), Bug-17509 (a late
writer cannot overwrite a recovery outcome), Bug-17567 (a retry re-runs only a
turn that is still streaming and otherwise replays the stored row), Bug-17568
(the judge-pending reaper and restart recovery never overwrite each other) and
Bug-17569 (a synchronous send whose turn recovery closed serves the stored
outcome with the project's trace settings).
"""
from __future__ import annotations

import asyncio
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from shared import core_restart, process_presence
from shared.agent import turn_ownership
from shared.agent.judge_reaper import reap_stranded_judge_pending
from shared.db.models import AgentConversation, AgentTurn, Project, ProjectAgentConfig
from src.api.conversations import _reserve_turn
from src.pipeline import TurnOutcome, persist_turn


@pytest.mark.asyncio
@pytest.mark.parametrize("same_conversation", [False, True])
async def test_sync_replay_returns_only_turns_in_its_conversation(same_conversation):
    """Bug-13426 / Bug-8989: replay keeps its own turn and refuses a reparented one."""
    from shared.auth.middleware import CurrentUser
    from shared.tests.scoped_records import scoped_scalar
    from src.api import conversations

    project_id, conversation_id, foreign_conversation_id, turn_id = (
        uuid.uuid4() for _ in range(4)
    )
    user = CurrentUser(
        user_id=str(uuid.uuid4()), tenant_id="tenant", email="analyst@example.com",
        role="member", raw_token="jwt",
    )
    conversation = SimpleNamespace(
        id=conversation_id, project_id=project_id, persona_id=None,
        model_personas={}, pinned_model_id=None,
        caller_kind="tenant_user", caller_ref=user.user_id,
    )
    stored_turn = SimpleNamespace(
        id=turn_id,
        conversation_id=conversation_id if same_conversation else foreign_conversation_id,
    )
    config = SimpleNamespace(project_id=project_id, daily_token_budget=0, daily_cost_budget_usd=0)
    db = AsyncMock()
    db.get = AsyncMock(side_effect=lambda entity, _id, **_options: (
        conversation if entity is conversations.AgentConversation else stored_turn
    ))
    db.scalar = AsyncMock(side_effect=scoped_scalar(db))
    db.execute = AsyncMock(return_value=_result_returning(
        stored_turn if same_conversation else None
    ))

    async def tenant_db(*_args):
        yield db

    with (
        patch.object(conversations, "get_tenant_db", tenant_db),
        patch.object(conversations, "_require_project_access_and_agent", AsyncMock(return_value=config)),
        patch.object(conversations, "require_model_persona_conversation"),
        patch.object(conversations, "validate_model_personas", AsyncMock()),
        patch.object(conversations, "_turn_working_scope", return_value=None),
        patch.object(conversations, "_reserve_turn", AsyncMock(return_value=SimpleNamespace(
            is_duplicate=True, existing_turn_id=turn_id, turn_index=1,
        ))),
        patch.object(conversations, "run_turn", AsyncMock(side_effect=RuntimeError("rerun"))) as run_turn,
        patch.object(conversations, "reconcile_budget_reservation", AsyncMock()),
        patch.object(conversations, "_resolve_persona_name", AsyncMock(return_value=None)),
        patch.object(conversations, "_redact_trace", return_value=stored_turn),
    ):
        if same_conversation:
            response = await conversations.send_message(
                project_id, conversation_id, conversations.MessageSend(text="question"),
                BackgroundTasks(), current_user=user, idempotency_key="same-key",
            )
            assert response is stored_turn
            run_turn.assert_not_awaited()
        else:
            with pytest.raises(HTTPException) as failure:
                await conversations.send_message(
                    project_id, conversation_id, conversations.MessageSend(text="question"),
                    BackgroundTasks(), current_user=user, idempotency_key="same-key",
                )
            assert failure.value.status_code == 404
            run_turn.assert_not_awaited()


def _result_returning(scalar_value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar_value
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["ok", "error"])
async def test_repeated_key_with_terminal_turn_does_not_reserve_second_turn(terminal_status):
    """A terminal keyed turn, including an error result, replays without a second reservation."""
    conv_id = uuid.uuid4()
    existing = SimpleNamespace(
        id=uuid.uuid4(), turn_index=3, status=terminal_status,
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_returning(existing))
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.scalar = AsyncMock()

    res = await _reserve_turn(
        db, conv_id, user_message="q", idempotency_key="key-1",
    )

    assert res.is_duplicate is True
    assert res.existing_turn_id == existing.id
    assert res.turn_index == 3
    # The critical guarantee: no second placeholder row is inserted.
    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_repeated_key_with_inflight_reservation_reuses_same_row():
    """A key whose reservation is still ``streaming`` reuses the same row and
    never creates a second turn. Under FR-07 a live reservation is attached to
    (``is_duplicate``: the pipeline is not run twice); Bug-10226 aligned this
    test with that rule. The orphan case is covered by the next test."""
    from datetime import datetime, timezone

    existing = SimpleNamespace(
        id=uuid.uuid4(), turn_index=2, status="streaming",
        created_at=datetime.now(timezone.utc),
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_returning(existing))
    db.add = MagicMock()
    db.commit = AsyncMock()

    res = await _reserve_turn(
        db, uuid.uuid4(), user_message="q", idempotency_key="key-2",
    )

    assert res.is_duplicate is True
    assert res.turn_index == 2
    assert res.existing_turn_id == existing.id
    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_repeated_key_with_orphaned_reservation_reruns_in_the_same_row():
    """Fail-safe: a ``streaming`` reservation older than ten minutes is treated
    as orphaned and is not withheld - the turn re-runs into the SAME row."""
    from datetime import datetime, timedelta, timezone

    existing = SimpleNamespace(
        id=uuid.uuid4(), turn_index=2, status="streaming",
        created_at=datetime.now(timezone.utc) - timedelta(minutes=11),
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_returning(existing))
    db.add = MagicMock()
    db.commit = AsyncMock()

    res = await _reserve_turn(
        db, uuid.uuid4(), user_message="q", idempotency_key="key-2",
    )

    assert res.is_duplicate is False
    assert res.turn_index == 2
    assert res.existing_turn_id == existing.id
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_fresh_key_reserves_a_new_placeholder():
    """First send for a key -> reserve a fresh placeholder stamped with the key."""
    conv_id = uuid.uuid4()
    db = AsyncMock()
    # Key lookup returns None, then the FOR UPDATE lock select returns a
    # (never-dereferenced) result.
    db.execute = AsyncMock(return_value=_result_returning(None))
    db.scalar = AsyncMock(return_value=4)  # max existing turn_index
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    res = await _reserve_turn(
        db, conv_id, user_message="hello", idempotency_key="key-3",
    )

    assert res.is_duplicate is False
    assert res.turn_index == 5
    db.add.assert_called_once()
    placeholder = db.add.call_args[0][0]
    assert placeholder.idempotency_key == "key-3"
    assert placeholder.status == "streaming"
    assert placeholder.turn_index == 5


@pytest.mark.asyncio
async def test_no_key_reserves_without_dedup():
    """Keyless callers are never deduped — a fresh turn always reserves."""
    conv_id = uuid.uuid4()
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_returning(None))
    db.scalar = AsyncMock(return_value=-1)
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    res = await _reserve_turn(
        db, conv_id, user_message="hello", idempotency_key=None,
    )

    assert res.is_duplicate is False
    assert res.turn_index == 0
    db.add.assert_called_once()
    placeholder = db.add.call_args[0][0]
    assert placeholder.idempotency_key is None


@pytest.mark.asyncio
async def test_concurrent_same_key_race_loser_neither_inserts_nor_runs_the_turn():
    """The concurrent same-key race yields one durable row and one run.

    Two first-attempts for the same ``(conversation_id, idempotency_key)`` both
    observe no existing turn and both wait on the conversation row lock. The
    winner reserves and commits; the loser, once it holds the lock, finds the
    winner's turn, inserts nothing, and is a duplicate, so it does not run the
    turn the winner is running (Bug-13562). It ends its transaction with a
    commit, which keeps the conversation and configuration it loaded.
    """
    from datetime import datetime, timezone

    conv_id = uuid.uuid4()
    key = "race-key"
    winner = SimpleNamespace(
        id=uuid.uuid4(), turn_index=7, status="streaming",
        created_at=datetime.now(timezone.utc),
    )

    db = AsyncMock()
    # 1. key lookup before the lock -> None (the winner had not committed);
    # 2. the FOR UPDATE conversation lock;
    # 3. key lookup under the lock -> the winner's committed placeholder.
    db.execute = AsyncMock(side_effect=[
        _result_returning(None),
        _result_returning(None),
        _result_returning(winner),
    ])
    db.add = MagicMock()

    res = await _reserve_turn(
        db, conv_id, user_message="q", idempotency_key=key,
    )

    assert (res.turn_index, res.existing_turn_id, res.is_duplicate) == (7, winner.id, True)
    db.add.assert_not_called()
    db.commit.assert_awaited_once()
    db.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_key_refuses_changed_group_or_persona_without_new_reservation():
    from fastapi import HTTPException
    scope = {"model_fact_groups": {"model": "group-a"}, "model_personas": {"model": "persona-a"}}
    existing = SimpleNamespace(id=uuid.uuid4(), turn_index=1, status="ok",
                               semantic_query={"working_scope": scope})
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_returning(existing))
    db.add = MagicMock()
    match = await _reserve_turn(db, uuid.uuid4(), user_message="q",
                               idempotency_key="same", working_scope=scope)
    assert match.is_duplicate
    for changed in [None, {**scope, "model_fact_groups": {"model": "group-b"}},
                    {**scope, "model_personas": {"model": "persona-b"}}]:
        with pytest.raises(HTTPException) as failure:
            await _reserve_turn(db, uuid.uuid4(), user_message="q",
                                idempotency_key="same", working_scope=changed)
        assert failure.value.status_code == 409
    db.add.assert_not_called()
    db.commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# Every process allowed to complete a keyed turn is one of its owners, so
# restart recovery closes it only once all of them have ended and no late
# writer replaces the recovery outcome. Real PostgreSQL: the reservation
# race, the owner set and the row locks are the behaviour under test.
# ---------------------------------------------------------------------------

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
_PRESENCE_SETTINGS = SimpleNamespace(
    DB_POOL_RETAINED=2, DB_POOL_IDLE_TTL_SECONDS=300,
    DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS=0, PROCESS_PRESENCE_CHECK_SECONDS=60,
)
_needs_db = pytest.mark.skipif(not _DB_URL, reason="requires an explicit disposable database")


@asynccontextmanager
async def _owned_turn_store(monkeypatch, pool, *names, extra_tables=()):
    """A tenant schema, one conversation, and a held presence per process name."""
    tables = ("projects", "project_agent_configs", "agent_conversations", "agent_turns", *extra_tables)
    async with pool.schema(_DB_URL, tables=tables) as schema:
        engine = create_async_engine(_DB_URL, connect_args={"server_settings": {"search_path": schema}})
        system_engine = create_async_engine(_DB_URL, poolclass=NullPool)
        monkeypatch.setattr(core_restart, "SystemSessionLocal", async_sessionmaker(system_engine))
        factory = async_sessionmaker(engine, expire_on_commit=False)
        presences = {}
        try:
            for name in names:
                presences[name] = process_presence.ProcessPresence(
                    uuid.uuid4(), _DB_URL, _PRESENCE_SETTINGS, lambda _process: None,
                )
                await presences[name].start()
            project = Project(id=uuid.uuid4(), slug=f"turns-{schema[-8:]}", display_name="Turns")
            conversation = AgentConversation(project_id=project.id, caller_kind="tenant_user",
                                             caller_ref="analyst")
            async with factory() as db:
                db.add(project)
                await db.flush()
                # The agent hides its thinking and physical SQL from callers.
                db.add_all([conversation, ProjectAgentConfig(
                    project_id=project.id, enabled=True, show_thought_process=False,
                    show_physical_query=False)])
                await db.commit()
            yield SimpleNamespace(factory=factory, engine=engine, presences=presences,
                                  conversation=conversation, project=project)
        finally:
            monkeypatch.setattr(process_presence, "_current", None)
            for presence in presences.values():
                await presence.close()
            await engine.dispose()
            await system_engine.dispose()


def _act_as(monkeypatch, presence):
    monkeypatch.setattr(process_presence, "_current", presence)


def _unaware(presence):
    """A process whose presence connection is gone but which has not noticed."""
    return SimpleNamespace(process_id=presence.process_id, alive=lambda: True)


async def _turn(store, turn_id):
    async with store.factory() as db:
        return await db.get(AgentTurn, turn_id)


def _answer(text):
    return TurnOutcome(answer_text=text, status="ok", plan=None, semantic_query=None,
                       routed_sql=None, route=None, rows_returned=1, guardrail_actions=[])


async def _send(monkeypatch, store, run_turn, idempotency_key=None, *, tasks=None, stream=False):
    """The REST and streaming send endpoints over the store's tenant schema.

    Sign-in, project access and persona checks are not under test; the
    reservation, the pipeline's persistence, the judge write and the response
    run as in production, on real sessions.
    """
    from shared.auth.middleware import CurrentUser
    from src.api import conversations

    async def tenant_db(_tenant):
        async with store.factory() as db:
            yield db

    monkeypatch.setattr(conversations, "get_tenant_db", tenant_db)
    monkeypatch.setattr(conversations, "require_project_chat_access", AsyncMock())
    monkeypatch.setattr(conversations, "require_model_persona_conversation", lambda *_args: None)
    monkeypatch.setattr(conversations, "validate_model_personas", AsyncMock())
    monkeypatch.setattr(conversations, "reconcile_budget_reservation", AsyncMock())
    monkeypatch.setattr(conversations, "run_turn", run_turn)
    user = CurrentUser(
        user_id="analyst", tenant_id="tenant", email="analyst@example.com",
        role="member", raw_token="jwt",
    )
    args = (store.project.id, store.conversation.id, conversations.MessageSend(text="q"))
    if stream:
        response = await conversations.send_message_stream(
            *args, current_user=user, idempotency_key=idempotency_key,
        )
        return "".join([chunk async for chunk in response.body_iterator])
    return await conversations.send_message(
        *args, tasks if tasks is not None else BackgroundTasks(),
        current_user=user, idempotency_key=idempotency_key,
    )


async def _wait_for_blocked_update(store):
    async with store.engine.connect() as probe:
        for _ in range(400):
            waiting = await probe.scalar(text(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
                " AND query ILIKE 'UPDATE agent_turns%'"
            ))
            # PostgreSQL reports session activity as of the first read in a
            # transaction: each probe reads in a transaction of its own.
            await probe.rollback()
            if waiting:
                return
            await asyncio.sleep(0.025)
    pytest.fail("restart recovery never waited for the row the reaper holds")


@_needs_db
@pytest.mark.asyncio
async def test_recovery_respects_takeovers_and_late_writers_cannot_overwrite_it(
    monkeypatch, tenant_schema_pool,
):
    async with _owned_turn_store(
        monkeypatch, tenant_schema_pool, "original", "retry_a", "retry_b", "other",
    ) as store:
        original, retry_a, retry_b, other = (
            store.presences[name] for name in ("original", "retry_a", "retry_b", "other"))
        conversation_id = store.conversation.id
        stale = datetime.now(timezone.utc) - timedelta(minutes=15)
        async with store.factory() as db:
            orphan = AgentTurn(conversation_id=conversation_id, turn_index=0, user_message="q",
                               status="streaming", idempotency_key="stale", created_at=stale,
                               owner_process_ids=[original.process_id])
            contested = AgentTurn(conversation_id=conversation_id, turn_index=1, user_message="q",
                                  status="streaming", owner_process_ids=[other.process_id])
            db.add_all([orphan, contested])
            await db.commit()
        await original.close()
        await other.close()

        # Two retries take the stale turn over at once; both become owners.
        for retry in (retry_a, retry_b):
            _act_as(monkeypatch, retry)
            async with store.factory() as db:
                taken = await _reserve_turn(db, conversation_id, user_message="q",
                                            idempotency_key="stale")
            assert (taken.existing_turn_id, taken.is_duplicate) == (orphan.id, False)
        assert (await _turn(store, orphan.id)).owner_process_ids == [
            original.process_id, retry_a.process_id, retry_b.process_id]

        # A takeover that lands after recovery decided its owners had ended,
        # and before it closed the turn, keeps the turn open.
        _act_as(monkeypatch, retry_a)
        decide = turn_ownership.abandoned_owners

        async def decided_then_taken_over(owners):
            ended = await decide(owners)
            async with store.factory() as db:
                assert await turn_ownership.join_turn(db, contested)
            return ended

        monkeypatch.setattr(turn_ownership, "abandoned_owners", decided_then_taken_over)
        async with store.factory() as db:
            assert await turn_ownership.close_abandoned_turns(db) == (0, 0)
        monkeypatch.setattr(turn_ownership, "abandoned_owners", decide)
        assert (await _turn(store, contested.id)).status == "streaming"

        # One retry ends: the other keeps the turn open.
        await retry_b.close()
        async with store.factory() as db:
            assert await turn_ownership.close_abandoned_turns(db) == (0, 0)
        assert (await _turn(store, orphan.id)).status == "streaming"

        # The last retry loses its presence connection without noticing: its
        # turns are closed, and its late answer is refused.
        await retry_a.close()
        _act_as(monkeypatch, _unaware(retry_a))
        async with store.factory() as db:
            assert await turn_ownership.close_abandoned_turns(db) == (2, 0)
        async with store.factory() as db:
            conversation = await db.get(AgentConversation, conversation_id)
            with pytest.raises(turn_ownership.TurnClosed):
                await persist_turn(db, conversation, 0, "q", _answer("Late answer."),
                                   time.monotonic())
        closed = await _turn(store, orphan.id)
        assert (closed.status, closed.answer_text, closed.owner_process_ids) == (
            "error", turn_ownership.RESTART_ANSWER, [])
        async with store.factory() as db:
            assert await turn_ownership.close_abandoned_turns(db) == (0, 0)


@_needs_db
@pytest.mark.asyncio
@pytest.mark.parametrize("transition", ["judged", "recovered"])
async def test_sync_retry_replays_a_turn_that_left_streaming_before_it_joined(
    monkeypatch, tenant_schema_pool, transition,
):
    """A retry of a stale reservation re-runs it only while it is still
    streaming. When the original's answer reaches judge_pending, or restart
    recovery closes the turn, between the retry's read and its join, the retry
    computes nothing and serves the stored row: the pending answer withheld,
    or the recovered failure."""
    from src.api import conversations

    async with _owned_turn_store(monkeypatch, tenant_schema_pool, "original", "retry") as store:
        original, retry = store.presences["original"], store.presences["retry"]
        async with store.factory() as db:
            stale = AgentTurn(
                conversation_id=store.conversation.id, turn_index=0, user_message="q",
                status="streaming", idempotency_key="same",
                created_at=datetime.now(timezone.utc) - timedelta(minutes=15),
                owner_process_ids=[original.process_id])
            db.add(stale)
            await db.commit()
        if transition == "recovered":
            await original.close()
        join = conversations.join_turn

        async def changed_then_joined(db, turn):
            async with store.factory() as other:
                if transition == "judged":
                    await other.execute(update(AgentTurn).where(AgentTurn.id == stale.id)
                                        .values(status="judge_pending",
                                                answer_text="Revenue was 42."))
                    await other.commit()
                else:
                    assert await turn_ownership.close_abandoned_turns(other) == (1, 0)
            return await join(db, turn)

        monkeypatch.setattr(conversations, "join_turn", changed_then_joined)
        _act_as(monkeypatch, retry)
        rerun = AsyncMock(side_effect=AssertionError("the retry must not compute again"))
        response = await _send(monkeypatch, store, rerun, idempotency_key="same")

        rerun.assert_not_awaited()
        stored = await _turn(store, stale.id)
        assert response.id == stale.id
        if transition == "judged":
            assert (response.status, response.answer_text) == (
                "judge_pending", conversations._JUDGE_PENDING_STATUS_MESSAGE)
            assert stored.owner_process_ids == [original.process_id]
        else:
            assert response.status == "error"
            assert stored.owner_process_ids == []


@_needs_db
@pytest.mark.asyncio
@pytest.mark.parametrize("closed_during", ["answer", "verdict"])
async def test_sync_send_serves_the_turn_recovery_closed_with_the_project_trace_settings(
    monkeypatch, tenant_schema_pool, closed_during,
):
    """Restart recovery closes the turn while the synchronous send computes its
    answer, or while the judge decides it. The refused write is rolled back and
    the stored outcome is served, with the project's trace settings applied."""
    from src.api import conversations
    from src.judge.judge import JudgeOutcome

    async with _owned_turn_store(monkeypatch, tenant_schema_pool, "server") as store:
        server = store.presences["server"]
        _act_as(monkeypatch, server)

        async def recover(expected):
            await server.close()
            _act_as(monkeypatch, _unaware(server))
            async with store.factory() as db:
                assert await turn_ownership.close_abandoned_turns(db) == expected

        async def answered(**kwargs):
            if closed_during == "answer":
                async with store.factory() as db:
                    await db.execute(update(AgentTurn).where(AgentTurn.id == kwargs["turn_id"])
                                     .values(thought_summary="thinking", routed_sql="SELECT 1"))
                    await db.commit()
                await recover((1, 0))
            outcome = _answer("Revenue was 42.")
            outcome.thought_summary, outcome.routed_sql = "thinking", "SELECT 1"
            return outcome

        async def judged(**_kwargs):
            await recover((0, 1))
            return JudgeOutcome(verdict="pass", reasoning="supported", metrics={})

        async def no_prompt(*_args, **_kwargs):
            raise RuntimeError("the judge prompt is not under test")

        monkeypatch.setattr(conversations, "run_judge", judged)
        monkeypatch.setattr("src.prompt.assembler.assemble_prompt", no_prompt)
        response = await _send(monkeypatch, store, answered)

        stored = await _turn(store, response.id)
        assert (stored.status, stored.owner_process_ids) == ("error", [])
        assert response.status == "error"
        assert "Revenue was 42." not in (response.answer_text or "")
        assert (response.thought_summary, response.routed_sql) == (None, None)


@_needs_db
@pytest.mark.asyncio
async def test_abandoned_async_review_keeps_the_released_answer(monkeypatch, tenant_schema_pool):
    from src.api import conversations

    async with _owned_turn_store(monkeypatch, tenant_schema_pool, "dead", "live") as store:
        dead, live = store.presences["dead"], store.presences["live"]
        rows = [
            AgentTurn(conversation_id=store.conversation.id, turn_index=index,
                      user_message="Revenue?", status="ok", answer_text="42",
                      query_result_sample=[{"Revenue": 42}], owner_process_ids=[dead.process_id])
            for index in range(4)
        ]
        abandoned, running, reviewed, _legacy = rows
        for row in (abandoned, running, reviewed):
            conversations._mark_review(row, "async")
        running.owner_process_ids.append(live.process_id)
        async with store.factory() as db:
            db.add_all(rows)
            await db.commit()
        await dead.close()

        async def recover():
            async with store.factory() as db:
                return await turn_ownership.close_abandoned_turns(db)

        # The verdict commits after the scan but before recovery takes its lock.
        async with store.factory() as db:
            await db.execute(update(AgentTurn).where(AgentTurn.id == reviewed.id)
                             .values(judge_verdict="pass"))
            recovery = asyncio.create_task(recover())
            await _wait_for_blocked_update(store)
            await db.commit()
        assert await recovery == (0, 1)
        for original in rows:
            saved = await _turn(store, original.id)
            response = conversations._redact_trace(saved, ProjectAgentConfig())
            assert (response.status, response.answer_text, response.query_result_sample) == (
                "ok", "42", [{"Revenue": 42}])
            assert response.judge_pending is (original is running)
            if original is abandoned:
                assert response.judge_verdict == "unknown"
                assert saved.owner_process_ids == []
            else:
                assert response.judge_verdict == ("pass" if original is reviewed else None)
                assert saved.owner_process_ids == original.owner_process_ids


@_needs_db
@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["sync", "stream"])
@pytest.mark.parametrize("handed_over", [False, True])
async def test_a_deferred_review_never_handed_over_ends_with_an_unknown_verdict(
    monkeypatch, tenant_schema_pool, path, handed_over,
):
    """Bug-18476: the answer commits with its deferred-review marker, then the
    next read fails before the reviewer receives the turn, while the process
    stays alive. The released answer stays and the review ends as unknown; a
    late reviewer cannot replace that outcome. A reviewer that does receive
    the turn keeps it pending until its own verdict lands."""
    from src.api import conversations
    from src.judge.judge import JudgeOutcome

    async with _owned_turn_store(monkeypatch, tenant_schema_pool, "server") as store:
        _act_as(monkeypatch, store.presences["server"])
        async with store.factory() as db:
            await db.execute(update(ProjectAgentConfig)
                             .where(ProjectAgentConfig.project_id == store.project.id)
                             .values(judge_mode="async"))
            await db.commit()
        if not handed_over:
            monkeypatch.setattr(conversations, "_resolve_persona_name",
                                AsyncMock(side_effect=ConnectionError("database restarting")))

        async def no_prompt(*_args, **_kwargs):
            raise RuntimeError("the judge prompt is not under test")

        async def answered(**_kwargs):
            return _answer("Revenue was 42.")

        monkeypatch.setattr("src.prompt.assembler.assemble_prompt", no_prompt)
        monkeypatch.setattr(conversations, "run_judge", AsyncMock(
            return_value=JudgeOutcome(verdict="pass", reasoning="supported", metrics={})))
        tasks = BackgroundTasks()
        reviewers = []
        def spawn(work):
            # Webhook deliveries are spawned too; only the reviewer is kept.
            if work.cr_code.co_name == "_judge_turn_background":
                reviewers.append(work)
            else:
                work.close()

        monkeypatch.setattr(conversations, "_spawn_background", spawn)
        if path == "sync":
            if handed_over:
                await _send(monkeypatch, store, answered, tasks=tasks)
            else:
                with pytest.raises(ConnectionError):
                    await _send(monkeypatch, store, answered, tasks=tasks)
            reviewers.extend(task.func() for task in tasks.tasks)
        else:
            async with store.factory() as db:
                placeholder = AgentTurn(conversation_id=store.conversation.id, turn_index=0,
                                        user_message="q", status="streaming",
                                        owner_process_ids=[store.presences["server"].process_id])
                db.add(placeholder)
                await db.commit()

            async def tenant_db(_tenant):
                async with store.factory() as db:
                    yield db

            monkeypatch.setattr(conversations, "get_tenant_db", tenant_db)
            monkeypatch.setattr(conversations, "reconcile_budget_reservation", AsyncMock())
            monkeypatch.setattr(conversations, "run_turn", answered)
            await conversations._run_turn_into_publisher(
                "tenant", store.project.id, store.conversation.id, 0, "q", "jwt",
                time.monotonic(), SimpleNamespace(emit=AsyncMock(), close=AsyncMock()),
                turn_id=placeholder.id, caller_owner=None,
            )

        assert len(reviewers) == (1 if handed_over else 0)
        async with store.factory() as db:
            stored = (await db.execute(select(AgentTurn))).scalar_one()
        before = conversations._redact_trace(stored, ProjectAgentConfig())
        assert (before.status, before.answer_text) == ("ok", "Revenue was 42.")
        assert before.judge_pending is handed_over
        assert before.judge_verdict == (None if handed_over else "unknown")

        # The reviewer runs now: a dispatched one decides, a late one cannot
        # replace the recorded outcome.
        late = reviewers or [conversations._judge_turn_background(
            "tenant", store.project.id, stored.id, store.conversation.id,
            "", "q", None, "Revenue was 42.", None, caller_owner=None)]
        await late[0]
        after = conversations._redact_trace(await _turn(store, stored.id), ProjectAgentConfig())
        assert (after.status, after.answer_text, after.judge_pending) == (
            "ok", "Revenue was 42.", False)
        assert after.judge_verdict == ("pass" if handed_over else "unknown")


@_needs_db
@pytest.mark.asyncio
async def test_judge_pending_reaper_and_restart_recovery_keep_the_first_outcome(
    monkeypatch, tenant_schema_pool,
):
    """The age-based judge-pending reaper and restart recovery both finish a
    stranded pending turn. Whichever commits first decides; the other leaves
    the turn alone, and no unvetted answer is released."""
    async with _owned_turn_store(monkeypatch, tenant_schema_pool, "first", "second") as store:
        first, second = store.presences["first"], store.presences["second"]
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        async with store.factory() as db:
            recovered_first = AgentTurn(
                conversation_id=store.conversation.id, turn_index=0, user_message="q",
                status="judge_pending", answer_text="Revenue was 42.", created_at=old,
                owner_process_ids=[first.process_id])
            reaped_first = AgentTurn(
                conversation_id=store.conversation.id, turn_index=1, user_message="q",
                status="judge_pending", answer_text="Revenue was 43.",
                owner_process_ids=[second.process_id])
            db.add_all([recovered_first, reaped_first])
            await db.commit()

        # Recovery first: the reaper finds nothing left to reap.
        await first.close()
        async with store.factory() as db:
            assert await turn_ownership.close_abandoned_turns(db) == (0, 1)
        async with store.factory() as db:
            assert await reap_stranded_judge_pending(db) == 0
            await db.commit()
        recovered = await _turn(store, recovered_first.id)
        assert (recovered.status, recovered.answer_text) == ("error", turn_ownership.RESTART_ANSWER)

        # The reaper first: recovery waits for the row and then leaves it.
        async with store.factory() as db:
            await db.execute(update(AgentTurn).where(AgentTurn.id == reaped_first.id)
                             .values(created_at=old))
            await db.commit()
        await second.close()
        async with store.factory() as reaper_db:
            assert await reap_stranded_judge_pending(reaper_db) == 1

            async def recover():
                async with store.factory() as db:
                    return await turn_ownership.close_abandoned_turns(db)

            recovery = asyncio.create_task(recover())
            await _wait_for_blocked_update(store)
            await reaper_db.commit()
        assert await recovery == (0, 0)
        reaped = await _turn(store, reaped_first.id)
        assert (reaped.status, reaped.owner_process_ids) == ("judge_blocked", [])
        assert "Revenue was 43." not in reaped.answer_text

        # Repeating either pass changes nothing.
        async with store.factory() as db:
            assert await turn_ownership.close_abandoned_turns(db) == (0, 0)
            assert await reap_stranded_judge_pending(db) == 0
        assert (await _turn(store, recovered_first.id)).status == "error"
        assert (await _turn(store, reaped_first.id)).status == "judge_blocked"


@_needs_db
@pytest.mark.asyncio
@pytest.mark.parametrize("mode, interrupt", [("off", False), ("async", True), ("async", False)])
async def test_delivered_answer_survives_review_interruption(
    monkeypatch, tenant_schema_pool, caplog, mode, interrupt,
):
    from src.api import conversations
    from src.judge.judge import JudgeOutcome

    async with _owned_turn_store(monkeypatch, tenant_schema_pool, "server") as store:
        _act_as(monkeypatch, store.presences["server"])
        async with store.factory() as db:
            await db.execute(update(ProjectAgentConfig).values(judge_mode=mode))
            await db.commit()

        started = asyncio.Event()

        async def judge(**kwargs):
            started.set()
            if interrupt:
                await asyncio.Event().wait()
            return JudgeOutcome("pass", "private reasoning", {})

        monkeypatch.setattr(conversations, "run_judge", judge)
        monkeypatch.setattr(conversations, "dispatch_event", AsyncMock())
        monkeypatch.setattr("src.prompt.assembler.assemble_prompt", AsyncMock(
            return_value=SimpleNamespace(system="private prompt", system_sections=[],
                                         grounding_matches=None, date_anchor=None),
        ))
        caplog.set_level("INFO", logger=conversations.__name__)
        monkeypatch.setattr(conversations.get_settings(), "BACKGROUND_TASK_MAX_ENTRIES", 1)
        tasks = BackgroundTasks()
        response = await _send(monkeypatch, store, AsyncMock(return_value=_answer("available")),
                               tasks=tasks)
        assert response.answer_text == "available"
        if mode == "async":
            with pytest.raises(HTTPException) as busy:
                await _send(monkeypatch, store, AsyncMock(return_value=_answer("too early")))
            assert busy.value.status_code == 429
        work = asyncio.create_task(tasks())
        if interrupt:
            await asyncio.wait_for(started.wait(), 2)
            work.cancel()
            with pytest.raises(asyncio.CancelledError):
                await work
        else:
            await work
        assert started.is_set() == (mode == "async")
        if mode == "async":
            # Keep the callback list alive to prove completion or cancellation frees the slot.
            async with store.factory() as db:
                await db.execute(update(ProjectAgentConfig).values(judge_mode="off"))
                await db.commit()
            following = await _send(monkeypatch, store, AsyncMock(return_value=_answer("next")))
            assert following.answer_text == "next"
        await store.presences["server"].close()
        async with store.factory() as db:
            assert await turn_ownership.close_abandoned_turns(db) == (0, int(interrupt))
        turn = await _turn(store, response.id)
        assert (turn.status, turn.answer_text) == ("ok", "available")
        assert turn.judge_verdict == ("unknown" if interrupt else "pass" if mode == "async" else None)
        reports = [r.getMessage() for r in caplog.records if "Agent async judge" in r.getMessage()]
        states = [] if mode == "off" else ["pending"] if interrupt else ["pending", "committed"]
        assert reports == [
            f"Agent async judge {state} tenant=tenant project={store.project.id} turn={turn.id}"
            for state in states
        ]


@_needs_db
@pytest.mark.asyncio
async def test_answer_stream_closes_while_only_task_slot_runs_async_review(
    monkeypatch, tenant_schema_pool,
):
    from src.api import conversations
    from src.judge.judge import JudgeOutcome

    async with _owned_turn_store(monkeypatch, tenant_schema_pool, "server") as store:
        _act_as(monkeypatch, store.presences["server"])
        async with store.factory() as db:
            await db.execute(update(ProjectAgentConfig).values(judge_mode="async"))
            await db.commit()

        started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def judge(**kwargs):
            started.set()
            await release.wait()
            finished.set()
            return JudgeOutcome("pass", "reviewed", {})

        monkeypatch.setattr(conversations, "run_judge", judge)
        monkeypatch.setattr(conversations, "dispatch_event", AsyncMock())
        monkeypatch.setattr(conversations.get_settings(), "BACKGROUND_TASK_MAX_ENTRIES", 1)
        monkeypatch.setattr("src.prompt.assembler.assemble_prompt", AsyncMock(
            return_value=SimpleNamespace(system="prompt", system_sections=[],
                                         grounding_matches=None, date_anchor=None),
        ))
        client = asyncio.create_task(_send(
            monkeypatch, store, AsyncMock(return_value=_answer("available")), stream=True,
        ))
        try:
            await asyncio.wait_for(started.wait(), 5)
            body = await asyncio.wait_for(asyncio.shield(client), 2)
            assert body.index("event: turn.completed") < body.index("event: turn.stream.closed")
            assert not finished.is_set()
        finally:
            release.set()
            await asyncio.gather(client, return_exceptions=True)
            await asyncio.gather(*list(conversations._background_tasks), return_exceptions=True)
        assert finished.is_set()
