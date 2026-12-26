"""Turn reservation and review recovery on real PostgreSQL.

The real asynchronous SQLAlchemy session matters here: a full rollback, and a
failed flush, expire every object the session loaded, and reading an expired
attribute afterwards fails. The reservation and the review recovery must keep
working from what the request already loaded or from the ids it captured, and
must count each judge and repair model call once whatever the failed commit
did (Bug-13562, Bug-13563, Bug-13564).
"""
from __future__ import annotations

import asyncio
import os
import time
import types
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import func, literal, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.agent import judge_reaper, turn_ownership
from shared.agent.judge_reaper import reap_stranded_judge_pending
from shared.agent.retention import soft_delete_inactive_conversations
from shared.db.models import (
    AgentConversation,
    AgentCostEntry,
    AgentTurn,
    AgentWebhookDlq,
    Project,
    ProjectAgentConfig,
    UserAccessBinding,
)
from src.api import agent_config, agent_log, conversations, maintenance
from src.auth.middleware import CurrentUser
from src.judge.judge import JudgeOutcome
from src.pipeline import TurnOutcome
from src.webhooks import dispatcher

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="requires an explicit disposable database"),
]

_TABLES = ("agent_turns", "agent_cost_ledger", "project_agent_configs",
           "user_access_bindings", "project_agent_models", "audit_events")
_HELD_ANSWER = "Held answer: revenue for Acme is 4.2M."
_KEY = "same-key"


@asynccontextmanager
async def _tenant(pool):
    async with pool.schema(_DB_URL, tables=_TABLES) as schema:
        engine = create_async_engine(
            _DB_URL, connect_args={"server_settings": {"search_path": schema}},
        )
        try:
            yield async_sessionmaker(engine, expire_on_commit=False)
        finally:
            await engine.dispose()


async def _seed(factory, *, held_turn: bool = False):
    project_id = uuid4()
    async with factory() as db:
        db.add(Project(id=project_id, slug=f"p-{project_id.hex[:8]}", display_name="Turns"))
        await db.flush()
        db.add(ProjectAgentConfig(project_id=project_id, enabled=True, judge_mode="sync"))
        conversation = AgentConversation(
            project_id=project_id, caller_kind="tenant_user", caller_ref="analyst",
        )
        db.add(conversation)
        await db.flush()
        turn = None
        if held_turn:
            turn = AgentTurn(
                conversation_id=conversation.id, turn_index=0, user_message="Revenue?",
                answer_text=_HELD_ANSWER, status="judge_pending",
                usage_input_tokens=100, usage_output_tokens=30,
            )
            db.add(turn)
        await db.commit()
    return project_id, conversation.id, (turn.id if turn is not None else None)


async def _send(factory, conversation_id, key=_KEY):
    """Reserve like a send does, then read the conversation it loaded first."""
    async with factory() as db:
        conversation = await db.get(AgentConversation, conversation_id)
        reservation = await conversations._reserve_turn(
            db, conversation_id, user_message="Revenue?", idempotency_key=key,
        )
        return reservation, conversation.caller_ref


async def _turn_count(factory, conversation_id) -> int:
    async with factory() as db:
        return await db.scalar(
            select(func.count()).select_from(AgentTurn)
            .where(AgentTurn.conversation_id == conversation_id)
        )


async def test_stop_targets_the_reservation_and_prevents_a_late_answer(tenant_schema_pool):
    from src.auth.middleware import CurrentUser
    from src.pipeline import TurnOutcome

    async with _tenant(tenant_schema_pool) as factory:
        project, conversation, _ = await _seed(factory)
        user = CurrentUser(user_id="analyst", tenant_id="tenant", email="a@example.org", role="tenant_admin")

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        with (
            patch.object(conversations, "get_tenant_db", tenant_db),
            patch.object(conversations, "_require_project_access_and_agent", AsyncMock()),
        ):
            # Stop before the send reserved its turn is final at once: the key
            # is reserved as a stopped turn, a repeated Stop and the late send
            # find that turn, and nothing runs.
            early = conversations.StopTurn(idempotency_key=_KEY, user_message="Revenue?")
            first = await conversations.stop_turn(project, conversation, early, user)
            assert first["status"] == "cancelled"
            assert await conversations.stop_turn(project, conversation, early, user) == first
            late, _ = await _send(factory, conversation)
            assert (late.is_duplicate, str(late.existing_turn_id), late.existing_status) == (
                True, first["turn_id"], "cancelled")
            async with factory() as db:
                rows = (await db.execute(select(AgentTurn))).scalars().all()
            listed = [conversations._redact_trace(row, ProjectAgentConfig()) for row in rows]
            assert [(t.idempotency_key, t.status, t.user_message) for t in listed] == [
                (_KEY, "cancelled", "Revenue?")]

            by_key = conversations.StopTurn(idempotency_key="running-key")
            reservation, _ = await _send(factory, conversation, key="running-key")
            turn_id = reservation.existing_turn_id
            for target in (by_key, conversations.StopTurn(turn_id=turn_id)):
                result = await conversations.stop_turn(project, conversation, target, user)
                assert result == {"turn_id": str(turn_id), "status": "cancelled"}
            _, other, held = await _seed(factory, held_turn=True)
            with pytest.raises(conversations.HTTPException) as error:
                await conversations.stop_turn(project, conversation, conversations.StopTurn(turn_id=held), user)
            assert error.value.status_code == 404
            async with factory() as db:
                owner = await db.get(AgentConversation, other)
                result = await conversations.stop_turn(owner.project_id, other, conversations.StopTurn(turn_id=held), user)
                assert result["status"] == "judge_pending"
                # A deleted conversation reserves no stopped turn.
                owner.deleted_at = func.now()
                await db.commit()
            with pytest.raises(conversations.HTTPException) as deleted:
                await conversations.stop_turn(
                    owner.project_id, other, conversations.StopTurn(idempotency_key="after-delete"), user)
            assert deleted.value.status_code == 404
            assert await _turn_count(factory, other) == 1

        async with factory() as db:
            with pytest.raises(conversations.TurnClosed):
                await conversations.persist_turn(
                    db, await db.get(AgentConversation, conversation), reservation.turn_index, "Revenue?",
                    TurnOutcome("Late answer", "ok", None, None, None, None, 0, []), 0,
                )
            await db.rollback()
            stopped = await db.get(AgentTurn, turn_id)
            assert stopped.status == "cancelled" and "stopped" in stopped.answer_text


async def test_racing_first_sends_with_one_key_reserve_one_turn(tenant_schema_pool):
    """Both sends miss the key before the conversation lock; the one that
    waited on the lock finds the winner's turn there and replays it."""
    real_lookup = conversations._reservation_for_key
    first_lookup_done: set[int] = set()
    both_missed = asyncio.Event()

    async def lookup_once_both_have_missed(db, *args):
        result = await real_lookup(db, *args)
        if id(db) not in first_lookup_done:
            assert result is None
            first_lookup_done.add(id(db))
            if len(first_lookup_done) == 2:
                both_missed.set()
            await both_missed.wait()
        return result

    async with _tenant(tenant_schema_pool) as factory:
        _project_id, conversation_id, _ = await _seed(factory)
        with patch.object(conversations, "_reservation_for_key", lookup_once_both_have_missed):
            results = await asyncio.wait_for(asyncio.gather(
                _send(factory, conversation_id), _send(factory, conversation_id),
            ), 30)

        reservations = [reservation for reservation, _caller in results]
        assert len({r.existing_turn_id for r in reservations}) == 1
        assert sorted(r.is_duplicate for r in reservations) == [False, True]
        assert [caller for _reservation, caller in results] == ["analyst", "analyst"]
        assert await _turn_count(factory, conversation_id) == 1


async def test_a_colliding_insert_keeps_the_loaded_conversation(tenant_schema_pool):
    """When the insert still meets the key's unique index, only its savepoint
    is rolled back: the winner's turn is returned and the conversation the
    send loaded stays readable."""
    real_lookup = conversations._reservation_for_key
    lookups = 0

    async def miss_until_the_insert(db, *args):
        nonlocal lookups
        lookups += 1
        return None if lookups <= 2 else await real_lookup(db, *args)

    async with _tenant(tenant_schema_pool) as factory:
        _project_id, conversation_id, _ = await _seed(factory)
        async with factory() as db:
            winner = AgentTurn(
                conversation_id=conversation_id, turn_index=0, user_message="Revenue?",
                status="ok", idempotency_key=_KEY,
            )
            db.add(winner)
            await db.commit()

        with patch.object(conversations, "_reservation_for_key", miss_until_the_insert):
            reservation, caller = await _send(factory, conversation_id)

        assert (reservation.existing_turn_id, reservation.is_duplicate) == (winner.id, True)
        assert caller == "analyst"
        assert await _turn_count(factory, conversation_id) == 1


@pytest.mark.parametrize("failure", ["flush_fails", "commit_acknowledgement_lost"])
async def test_a_failed_review_save_settles_the_turn_and_counts_each_call_once(
    tenant_schema_pool, failure,
):
    """The review of a held turn ran the judge and a narration repair, then its
    save failed. Recovery finds the turn by the captured id on a fresh session:
    a save that never reached the database leaves the turn blocked with both
    calls' spend; a save whose acknowledgement was lost keeps its verdict and
    its spend, written once."""
    async with _tenant(tenant_schema_pool) as factory:
        project_id, conversation_id, turn_id = await _seed(factory, held_turn=True)

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        async def repaired(**kwargs):
            kwargs["cost_records"].append(
                conversations._model_call_cost(None, "openai", 70, 20),
            )
            return conversations._NarrationRepairAttempt(
                repaired_answer="Repaired answer.",
                judge_outcome=JudgeOutcome(verdict="pass", reasoning="ok", metrics={}),
                accepted=True, actions=[],
            )

        async with factory() as request_db:
            cfg = (await request_db.execute(
                select(ProjectAgentConfig).where(ProjectAgentConfig.project_id == project_id)
            )).scalar_one()
            turn = await request_db.get(AgentTurn, turn_id)
            captured_turn_id = turn.id
            if failure == "flush_fails":
                # A row the database refuses: its project does not exist.
                request_db.add(AgentCostEntry(
                    id=uuid4(), project_id=uuid4(), provider="openai",
                    input_tokens=1, output_tokens=1, estimated_cost_usd=0.0,
                ))
            else:
                real_commit = request_db.commit

                async def commit_then_lose_the_acknowledgement():
                    await real_commit()
                    raise ConnectionResetError("connection lost after the commit")

                request_db.commit = commit_then_lose_the_acknowledgement
            costs: list = []
            with (
                patch.object(conversations, "get_tenant_db", tenant_db),
                patch.object(conversations, "_repair_narration_after_sync_judge_fail", repaired),
            ):
                with pytest.raises(Exception):
                    await conversations._apply_sync_judge_to_turn(
                        db=request_db, cfg=cfg, project_id=project_id, turn=turn,
                        outcome=types.SimpleNamespace(
                            status="ok", answer_text=_HELD_ANSWER, result_row_count=1,
                        ),
                        judge_outcome=JudgeOutcome(
                            verdict="fail", reasoning="r", metrics={}, repairable=True,
                            usage_input_tokens=150, usage_output_tokens=50,
                            provider="anthropic",
                        ),
                        system_prompt="s", narration_system_prompt="n",
                        user_message="Revenue?", sample_rows=None,
                        conversation_history=[], system_sections=None,
                        grounding_matches=None, date_anchor=None, cost_records=costs,
                    )
                served, served_cfg = await conversations._fail_closed_judge_block(
                    request_db, "tenant", project_id, captured_turn_id, costs,
                    conversation_id=conversation_id, caller_owner=("tenant_user", "analyst"),
                    turn=turn, cfg=cfg,
                )
                # The very next operation may need the only tenant connection.
                assert request_db.bind.pool.checkedout() == 0

        async with factory() as db:
            stored = await db.get(AgentTurn, turn_id)
            ledger = (await db.scalars(
                select(AgentCostEntry).where(AgentCostEntry.turn_id == turn_id)
            )).all()
        assert sorted((e.provider, e.input_tokens, e.output_tokens) for e in ledger) == [
            ("anthropic", 150, 50), ("openai", 70, 20),
        ]
        assert (stored.usage_input_tokens, stored.usage_output_tokens) == (320, 100)
        if failure == "flush_fails":
            assert (stored.status, stored.judge_verdict) == ("judge_blocked", "unknown")
        else:
            assert (stored.status, stored.judge_verdict) == ("ok", "pass")
            assert stored.answer_text == "Repaired answer."
        public = conversations._redact_trace(served, served_cfg)
        assert public.status == stored.status
        assert _HELD_ANSWER not in public.model_dump_json()


@pytest.fixture
async def chat_store(tenant_schema_pool, monkeypatch):
    async with _tenant(tenant_schema_pool) as factory:
        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        for module in (conversations, agent_config, agent_log):
            monkeypatch.setattr(module, "get_tenant_db", tenant_db)
        project, chat, turn = await _seed(factory, held_turn=True)
        admin = CurrentUser("analyst", "tenant", "analyst", "tenant_admin")
        yield factory, project, chat, turn, admin


async def test_disabled_feedback_and_deleted_history_refuse_writes_and_replay(chat_store):
    factory, project, chat, turn, admin = chat_store
    async with factory() as db:
        cfg = await db.scalar(select(ProjectAgentConfig))
        cfg.feedback_enabled = False
        await db.commit()
    vote = conversations.FeedbackBody(vote="up")
    with pytest.raises(HTTPException) as disabled:
        await conversations.submit_feedback(project, chat, turn, vote, admin)
    assert disabled.value.status_code == 409
    async with factory() as db:
        assert (await db.get(AgentTurn, turn)).user_feedback is None
        (await db.scalar(select(ProjectAgentConfig))).feedback_enabled = True
        await db.commit()
    await conversations.delete_conversation(project, chat, admin)
    async with factory() as db:
        with pytest.raises(ValueError, match="Conversation unavailable for judge history"):
            await conversations._prior_turns_for_judge(db, chat)
    message = conversations.MessageSend(text="Revenue?")
    for request in (
        lambda: conversations.get_conversation(project, chat, admin),
        lambda: conversations.list_turns(project, chat, admin),
        lambda: conversations.patch_conversation(project, chat, conversations.ConversationPatch(pinned=True), admin),
        lambda: conversations.submit_feedback(project, chat, turn, vote, admin),
        lambda: conversations.send_message(project, chat, message, BackgroundTasks(), admin, _KEY),
        lambda: conversations.send_message_stream(project, chat, message, admin, _KEY),
    ):
        with pytest.raises(HTTPException) as deleted:
            await request()
        assert deleted.value.status_code == 404
    assert await _turn_count(factory, chat) == 1


async def test_log_and_config_show_only_permitted_content(chat_store):
    factory, project, chat, turn, admin = chat_store
    modeller = CurrentUser("author", "tenant", "author", "member")
    async with factory() as db:
        db.add(UserAccessBinding(user_identity="author", project_id=project, role="modeler"))
        cfg = await db.scalar(select(ProjectAgentConfig))
        cfg.enable_agent_log_screen = True
        cfg.webhook_url = "https://receiver.example/private"
        cfg.webhook_signing_secret = b"existing"
        row = await db.get(AgentTurn, turn)
        row.status = "judge_blocked"
        row.llm_plan = {"original_answer_blocked": _HELD_ANSWER}
        row.semantic_query = {"row_sample": [_HELD_ANSWER]}
        row.citations = [_HELD_ANSWER]
        row.thought_summary = row.judge_reasoning = row.llm_raw_response = _HELD_ANSWER
        row.guardrail_actions = [{"detail": _HELD_ANSWER}]
        await db.commit()
    for caller in (modeller, admin):
        log = await agent_log.get_agent_log(project, caller, None, None, None, None, 1, 25)
        assert log.total == 1 and log.items[0].turn_id == turn
        assert (_HELD_ANSWER in log.model_dump_json()) == (caller is admin)
        response = await agent_config.get_agent_config(project, caller)
        assert response.webhook_configured is True
        assert response.webhook_url == (cfg.webhook_url if caller is admin else None)
    await conversations.delete_conversation(project, chat, admin)
    assert (await agent_log.get_agent_log(project, admin, None, None, None, None, 1, 25)).total == 0

    saved = await agent_config.upsert_agent_config(
        project, agent_config.AgentConfigUpsert(display_name="Sales", webhook_url=None), modeller,
    )
    assert saved.webhook_configured and saved.webhook_url is None
    patched = await agent_config.patch_agent_config(
        project, agent_config.AgentConfigPatch(display_name="Sales team", webhook_url=""), modeller,
    )
    assert patched.webhook_configured and patched.webhook_url is None
    assert (await agent_config.get_agent_config(project, admin)).webhook_url == cfg.webhook_url
    cleared = await agent_config.patch_agent_config(
        project, agent_config.AgentConfigPatch(webhook_url=None), admin,
    )
    assert not cleared.webhook_configured and cleared.webhook_url is None
    assert not (await agent_config.get_agent_config(project, modeller)).webhook_configured


async def test_agent_cannot_lose_its_last_model_and_disabled_picker_is_hidden(chat_store):
    _, project, chat, turn, admin = chat_store
    with pytest.raises(HTTPException) as empty:
        await agent_config.replace_allow_list(project, agent_config.AllowListReplace(model_ids=[]), admin)
    assert empty.value.status_code == 400 and "model_ids" in empty.value.detail
    await agent_config.patch_agent_config(project, agent_config.AgentConfigPatch(enabled=False), admin)
    assert await agent_config.replace_allow_list(project, agent_config.AllowListReplace(model_ids=[]), admin) == []
    with pytest.raises(HTTPException) as disabled:
        await agent_config.list_selectable_models(project, admin)
    assert disabled.value.status_code == 404
    # Bug-19096: an agent disabled after the request was admitted replays nothing.
    publisher = conversations.EventPublisher()
    await conversations._replay_turn_into_publisher(
        "tenant", project, chat, turn, publisher, caller_owner=None,
    )
    assert [(event.name, event.data) async for event in publisher.drain()] == [
        ("turn.error", {"reason": "turn_not_found"}),
    ]


@pytest.mark.parametrize("state", ["streaming", "cancelled", "interrupted"])
async def test_retry_reports_the_original_state_on_both_transports(chat_store, state):
    factory, project, chat, turn, admin = chat_store
    body = conversations.MessageSend(text="Revenue?")
    if state == "interrupted":
        with patch.object(conversations, "run_turn", AsyncMock(side_effect=asyncio.CancelledError)):
            with pytest.raises(asyncio.CancelledError):
                await conversations.send_message(project, chat, body, BackgroundTasks(), admin, _KEY)
        async with factory() as db:
            row = await db.scalar(select(AgentTurn).where(AgentTurn.idempotency_key == _KEY))
            assert row.status == state and "interrupted" in row.answer_text
            turn = row.id
    else:
        async with factory() as db:
            row = await db.get(AgentTurn, turn)
            row.status = state
            row.idempotency_key = _KEY
            row.answer_text = "This answer was stopped before it finished." if state == "cancelled" else None
            await db.commit()
    count = await _turn_count(factory, chat)
    reply = await conversations.send_message(project, chat, body, BackgroundTasks(), admin, _KEY)
    assert reply.id == turn
    if state == "streaming":
        assert reply.status == state and "still being answered" in reply.answer_text
    elif state == "cancelled":
        # The user stopped it: a different outcome from a service interruption.
        assert reply.status == state and reply.answer_text == "This answer was stopped before it finished."
    else:
        assert reply.status == "interrupted" and "ask again" in reply.answer_text
    stream = await conversations.send_message_stream(project, chat, body, admin, _KEY)
    events = "".join([chunk async for chunk in stream.body_iterator])
    assert str(turn) in events and reply.answer_text in events and f'"status":"{reply.status}"' in events
    assert await _turn_count(factory, chat) == count


async def test_retention_spares_pinned_chats_until_unpinned(chat_store):
    factory, project, chat, _, admin = chat_store
    async with factory() as db:
        row = await db.get(AgentConversation, chat)
        row.last_active_at = datetime.now(timezone.utc) - timedelta(days=60)
        row.pinned_at = row.last_active_at
        await db.commit()
        assert await soft_delete_inactive_conversations(db, project, 30) == 0
    await conversations.patch_conversation(project, chat, conversations.ConversationPatch(pinned=False), admin)
    async with factory() as db:
        # Unpinning itself counts as activity. Age the chat again.
        (await db.get(AgentConversation, chat)).last_active_at = datetime.now(timezone.utc) - timedelta(days=60)
        await db.commit()
        assert await soft_delete_inactive_conversations(db, project, 30) == 1
        await db.commit()
        assert (await db.get(AgentConversation, chat)).deleted_at is not None


@pytest.mark.parametrize("transport", ["sync", "stream"])
async def test_resuming_expired_conversation_prevents_retention_deletion(chat_store, transport):
    factory, project, chat, _turn, admin = chat_store
    expired_at = datetime.now(timezone.utc) - timedelta(days=31)
    async with factory() as db:
        cfg = await db.scalar(select(ProjectAgentConfig))
        cfg.judge_mode = "off"
        cfg.conversation_retention_days = 30
        row = await db.get(AgentConversation, chat)
        row.last_active_at = expired_at
        row.pinned_at = None
        await db.commit()

    admitted = asyncio.Event()
    proceed = asyncio.Event()
    answer = "Resumed revenue is 4.2M."

    async def suspended_run_turn(**_kwargs):
        admitted.set()
        await asyncio.wait_for(proceed.wait(), 10)
        return TurnOutcome(
            answer_text=answer, status="ok", plan=None, semantic_query=None,
            routed_sql=None, route=None, rows_returned=1, guardrail_actions=[],
        )

    key = f"resume-{transport}"
    body = conversations.MessageSend(text="Revenue?")
    with (
        patch.object(conversations, "run_turn", suspended_run_turn),
        patch.object(conversations, "dispatch_event", AsyncMock()),
    ):
        if transport == "sync":
            pending = asyncio.create_task(
                conversations.send_message(project, chat, body, BackgroundTasks(), admin, key)
            )
            try:
                await asyncio.wait_for(admitted.wait(), 10)
                async with factory() as retention_db:
                    assert await soft_delete_inactive_conversations(retention_db, project, 30) == 0
                    await retention_db.commit()
                    refreshed = await retention_db.get(AgentConversation, chat)
                    assert refreshed.deleted_at is None
                    assert refreshed.last_active_at > expired_at
            finally:
                proceed.set()
            reply = await asyncio.wait_for(pending, 10)
            assert reply.status == "ok" and reply.answer_text == answer
            turn_id = reply.id
        else:
            stream = await conversations.send_message_stream(project, chat, body, admin, key)
            try:
                await asyncio.wait_for(admitted.wait(), 10)
                async with factory() as retention_db:
                    assert await soft_delete_inactive_conversations(retention_db, project, 30) == 0
                    await retention_db.commit()
                    refreshed = await retention_db.get(AgentConversation, chat)
                    assert refreshed.deleted_at is None
                    assert refreshed.last_active_at > expired_at
            finally:
                proceed.set()
            events = "".join([chunk async for chunk in stream.body_iterator])
            assert "turn.completed" in events and answer in events
            async with factory() as db:
                stored = await db.scalar(select(AgentTurn).where(AgentTurn.idempotency_key == key))
                assert stored is not None and stored.status == "ok"
                turn_id = stored.id

        count_after_completion = await _turn_count(factory, chat)
        if transport == "sync":
            replayed = await conversations.send_message(
                project, chat, body, BackgroundTasks(), admin, key,
            )
            assert replayed.id == turn_id and replayed.answer_text == answer
        else:
            replay_stream = await conversations.send_message_stream(project, chat, body, admin, key)
            replay_events = "".join([chunk async for chunk in replay_stream.body_iterator])
            assert str(turn_id) in replay_events and answer in replay_events
        assert await _turn_count(factory, chat) == count_after_completion

    loaded = await conversations.get_conversation(project, chat, admin)
    assert loaded.id == chat
    turns = await conversations.list_turns(project, chat, admin)
    assert any(item.id == turn_id and item.answer_text == answer for item in turns)


async def test_stale_reservation_takeover_prevents_retention_deletion(chat_store):
    factory, project, chat, turn_id, admin = chat_store
    expired_at = datetime.now(timezone.utc) - timedelta(days=31)
    stale_at = datetime.now(timezone.utc) - timedelta(minutes=15)
    previous_owner = uuid4()
    taker_owner = uuid4()
    key = "stale-takeover"
    async with factory() as db:
        cfg = await db.scalar(select(ProjectAgentConfig))
        cfg.judge_mode = "off"
        cfg.conversation_retention_days = 30
        row = await db.get(AgentConversation, chat)
        row.last_active_at = expired_at
        row.pinned_at = None
        stale = await db.get(AgentTurn, turn_id)
        stale.status = "streaming"
        stale.idempotency_key = key
        stale.created_at = stale_at
        stale.answer_text = None
        stale.owner_process_ids = [previous_owner]
        await db.commit()

    admitted = asyncio.Event()
    proceed = asyncio.Event()
    answer = "Recovered stale revenue is 4.2M."

    async def suspended_run_turn(**_kwargs):
        admitted.set()
        await asyncio.wait_for(proceed.wait(), 10)
        return TurnOutcome(
            answer_text=answer, status="ok", plan=None, semantic_query=None,
            routed_sql=None, route=None, rows_returned=1, guardrail_actions=[],
        )

    before_count = await _turn_count(factory, chat)
    body = conversations.MessageSend(text="Revenue?")
    with (
        patch.object(turn_ownership, "current_owner", return_value=taker_owner),
        patch.object(conversations, "run_turn", suspended_run_turn),
        patch.object(conversations, "dispatch_event", AsyncMock()),
    ):
        pending = asyncio.create_task(
            conversations.send_message(project, chat, body, BackgroundTasks(), admin, key)
        )
        try:
            await asyncio.wait_for(admitted.wait(), 10)
            async with factory() as retention_db:
                assert await soft_delete_inactive_conversations(retention_db, project, 30) == 0
                await retention_db.commit()
                refreshed = await retention_db.get(AgentConversation, chat)
                assert refreshed.deleted_at is None
                assert refreshed.last_active_at > expired_at
        finally:
            proceed.set()
        reply = await asyncio.wait_for(pending, 10)

    assert reply.id == turn_id and reply.status == "ok" and reply.answer_text == answer
    assert await _turn_count(factory, chat) == before_count
    turns = await conversations.list_turns(project, chat, admin)
    assert any(item.id == turn_id and item.answer_text == answer for item in turns)


@pytest.mark.parametrize("transport", ["sync", "stream"])
async def test_stale_retry_waits_for_completion_and_replays_once(chat_store, transport):
    factory, project, chat, turn_id, admin = chat_store
    original, retry = uuid4(), uuid4()
    owner = ContextVar("owner", default=original)
    async with factory() as db:
        (await db.scalar(select(ProjectAgentConfig))).judge_mode = "off"
        row = await db.get(AgentTurn, turn_id)
        row.status = "streaming"
        row.answer_text = None
        row.idempotency_key = _KEY
        row.created_at = datetime.now(timezone.utc) - timedelta(minutes=15)
        row.owner_process_ids = [original]
        await db.commit()

    body = conversations.MessageSend(text="Revenue?")
    answer = "Revenue is 4.2M."
    persisting = asyncio.Event()
    retry_pid = asyncio.get_running_loop().create_future()
    persist = conversations.persist_turn
    active = conversations._require_scoped_conversation

    async def observe_admission(db, *args, **kwargs):
        if persisting.is_set() and not retry_pid.done():
            retry_pid.set_result(await db.scalar(select(func.pg_backend_pid())))
        return await active(db, *args, **kwargs)

    async def hold_completion(**kwargs):
        turn = await persist(**kwargs)
        persisting.set()
        waiter = await retry_pid
        db = kwargs["db"]
        # Release the writer only when PostgreSQL confirms that the other
        # request is waiting on this transaction. No timing assumptions.
        with db.no_autoflush:
            writer = await db.scalar(select(func.pg_backend_pid()))
            while writer not in await db.scalar(select(func.pg_blocking_pids(waiter))):
                pass
        return turn

    async def send():
        if transport == "sync":
            result = await conversations.send_message(project, chat, body, BackgroundTasks(), admin, _KEY)
            assert (result.id, result.status, result.answer_text) == (turn_id, "ok", answer)
        else:
            stream = await conversations.send_message_stream(project, chat, body, admin, _KEY)
            events = "".join([chunk async for chunk in stream.body_iterator])
            assert "turn.completed" in events and str(turn_id) in events and answer in events

    async def retry_send():
        await persisting.wait()
        owner.set(retry)
        await send()

    outcome = TurnOutcome(
        answer_text=answer, status="ok", plan=None, semantic_query=None,
        routed_sql=None, route=None, rows_returned=1, guardrail_actions=[],
    )
    with (
        patch.object(turn_ownership, "current_owner", owner.get),
        patch.object(conversations, "_require_scoped_conversation", observe_admission),
        patch.object(conversations, "persist_turn", hold_completion),
        patch.object(conversations, "run_turn", AsyncMock(return_value=outcome)) as generate,
        patch.object(conversations, "dispatch_event", AsyncMock()),
    ):
        await asyncio.wait_for(asyncio.gather(send(), retry_send()), 20)
        assert generate.await_count == 1

    async with factory() as db:
        saved = (await db.execute(select(AgentTurn).where(
            AgentTurn.conversation_id == chat, AgentTurn.idempotency_key == _KEY,
        ))).scalar_one()
        assert (saved.id, saved.status, saved.answer_text) == (turn_id, "ok", answer)
        assert saved.owner_process_ids == [original]
        assert (await db.get(AgentConversation, chat)).deleted_at is None


@pytest.mark.parametrize("transport", ["sync", "stream"])
async def test_long_running_turn_entering_sync_review_keeps_full_review_window(
    chat_store, monkeypatch, transport,
):
    factory, project, chat, seeded_turn_id, admin = chat_store
    monkeypatch.setenv("JUDGE_PENDING_MAX_AGE_MINUTES", "1")
    async with factory() as db:
        cfg = await db.scalar(select(ProjectAgentConfig))
        cfg.judge_mode = "sync"
        seeded = await db.get(AgentTurn, seeded_turn_id)
        old_created_at = await db.scalar(select(func.clock_timestamp())) - timedelta(minutes=5)
        seeded.created_at = old_created_at
        seeded.judge_pending_since = old_created_at
        await db.commit()

    answer = "Verified revenue is 4.2M."
    captured_turn_id: list = []
    reaped_during_review: list[int] = []
    started = finished = None

    async def slow_run_turn(**kwargs):
        nonlocal started, finished
        execution = kwargs["db"]
        started = await execution.scalar(select(func.transaction_timestamp()))
        turn_id = kwargs["turn_id"]
        captured_turn_id.append(turn_id)
        async with factory() as other_db:
            await other_db.execute(
                update(AgentTurn)
                .where(AgentTurn.id == turn_id)
                .values(created_at=old_created_at)
            )
            await other_db.commit()
        finished = await execution.scalar(select(func.clock_timestamp()))
        assert started < finished
        return TurnOutcome(
            answer_text=answer, status="ok", plan={"tool": "query"},
            semantic_query=None, routed_sql=None, route=None,
            rows_returned=1, guardrail_actions=[],
        )

    async def review_after_recovery_pass(**_kwargs):
        async with factory() as other_db:
            stored = await other_db.get(AgentTurn, captured_turn_id[0])
            assert stored.status == "judge_pending"
            assert stored.judge_pending_since is not None
            assert stored.judge_pending_since >= finished > started
            # Advance only the sweep clock so its one-minute cutoff falls
            # inside generation. The real selector and locks run in PostgreSQL.
            cutoff = started + (finished - started) / 2
            assert started < cutoff < stored.judge_pending_since
            with patch.object(
                judge_reaper.func, "statement_timestamp",
                return_value=literal(cutoff + timedelta(minutes=1)),
            ):
                reaped = await reap_stranded_judge_pending(other_db)
            await other_db.commit()
            reaped_during_review.append(reaped)
        return JudgeOutcome(verdict="pass", reasoning="Supported.", metrics={})

    prompt_bundle = types.SimpleNamespace(
        system="sys", system_sections=None, grounding_matches=None, date_anchor=None,
    )
    body = conversations.MessageSend(text="Revenue?")
    with (
        patch.object(conversations, "run_turn", slow_run_turn),
        patch.object(conversations, "run_judge", review_after_recovery_pass),
        patch("src.prompt.assembler.assemble_prompt", AsyncMock(return_value=prompt_bundle)),
        patch.object(conversations, "dispatch_event", AsyncMock()),
    ):
        if transport == "sync":
            reply = await conversations.send_message(
                project, chat, body, BackgroundTasks(), admin, f"sync-review-{transport}",
            )
            assert reply.status == "ok" and reply.answer_text == answer
        else:
            stream = await conversations.send_message_stream(
                project, chat, body, admin, f"sync-review-{transport}",
            )
            events = "".join([chunk async for chunk in stream.body_iterator])
            assert "turn.completed" in events and answer in events

    assert reaped_during_review == [1]
    async with factory() as db:
        overdue = await db.get(AgentTurn, seeded_turn_id)
        assert overdue.status == "judge_blocked" and overdue.owner_process_ids == []
        assert _HELD_ANSWER not in overdue.answer_text
        final = await db.get(AgentTurn, captured_turn_id[0])
        assert final.status == "ok" and final.judge_verdict == "pass"
        assert final.answer_text == answer
        assert final.judge_pending_since is not None


async def test_first_save_uses_template_only_for_omitted_settings(chat_store):
    factory, _, _, _, admin = chat_store
    project = uuid4()
    async with factory() as db:
        db.add(Project(id=project, slug="template", display_name="Template"))
        await db.commit()
    first = await agent_config.upsert_agent_config(
        project, agent_config.AgentConfigUpsert(enable_agent_log_screen=False), admin,
    )
    assert first.conversation_retention_days == 90 and not first.enable_agent_log_screen
    replaced = await agent_config.upsert_agent_config(project, agent_config.AgentConfigUpsert(), admin)
    assert replaced.conversation_retention_days == 30


@pytest.mark.parametrize("status", ["clarify", "refused", "ok"])
async def test_reviewed_planner_reply_keeps_its_status_in_history(tenant_schema_pool, status):
    from src.pipeline import TurnOutcome, persist_turn
    from src.prompt.assembler import (
        _conversation_history, _format_history, eligible_history, withheld_history_turn_ids,
    )

    async with _tenant(tenant_schema_pool) as factory:
        project_id, conversation_id, _ = await _seed(factory)
        question = "Show sales"
        plan, answer = {
            "clarify": ({"clarify": {"question": "Which region?"}}, "Which region?"),
            "refused": ({"refuse": {"message": "Not allowed"}}, "Not allowed"),
            "ok": ({"query": {"measures": ["sales"]}}, "No sales in Europe"),
        }[status]
        async with factory() as db:
            cfg = (await db.execute(select(ProjectAgentConfig))).scalar_one()
            conversation = await db.get(AgentConversation, conversation_id)
            outcome = TurnOutcome(
                status=status, plan=plan, answer_text=answer,
                semantic_query=plan.get("query"), routed_sql=None, route=None, rows_returned=0,
                guardrail_actions=[], diagnostics={"planner_reply": status != "ok"},
            )
            turn = await persist_turn(db, conversation, 0, question, outcome, time.monotonic())
            turn.status = "judge_pending"
            await db.commit()
            await conversations._apply_sync_judge_to_turn(
                db=db, cfg=cfg, project_id=project_id, turn=turn, outcome=outcome,
                judge_outcome=JudgeOutcome(verdict="pass", reasoning="ok", metrics={}),
                system_prompt="s", narration_system_prompt="n", user_message=turn.user_message,
                sample_rows=None, conversation_history=[], system_sections=None,
                grounding_matches=None, date_anchor=None, cost_records=[],
            )
        async with factory() as db:
            conversation = await db.get(AgentConversation, conversation_id)
            history = await _conversation_history(db, conversation)
            assert history[0].status == status
            assert history[0].query_result_rows == 0
            visible = eligible_history(history)
            planner = _format_history(visible, withheld_turn_ids=await withheld_history_turn_ids(db, visible))
            judge = str(await conversations._prior_turns_for_judge(db, conversation_id))
            for context in (planner, judge):
                assert (question in context) == (status != "refused")
                assert (answer in context) == (status == "clarify")


@pytest.mark.parametrize("days", [30, 0])
async def test_purge_keeps_pinned_history_and_other_projects(tenant_schema_pool, monkeypatch, days):
    async with _tenant(tenant_schema_pool) as factory:
        project_id, pinned_id, _ = await _seed(factory, held_turn=True)
        _, foreign_id, _ = await _seed(factory, held_turn=True)
        now = datetime.now(timezone.utc)
        old = now - timedelta(days=60)
        async with factory() as db:
            pinned = await db.get(AgentConversation, pinned_id)
            pinned.pinned_at = now
            pinned.last_active_at = old
            foreign = await db.get(AgentConversation, foreign_id)
            foreign.last_active_at = old
            recent = AgentConversation(project_id=project_id, caller_kind="tenant_user", caller_ref="reader")
            inactive = AgentConversation(
                project_id=project_id, caller_kind="tenant_user", caller_ref="reader", last_active_at=old,
            )
            db.add_all([recent, inactive])
            await db.flush()
            db.add(AgentTurn(conversation_id=inactive.id, turn_index=0, user_message="Revenue?", status="ok"))
            await db.commit()

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        monkeypatch.setattr(maintenance, "get_tenant_db", tenant_db)
        result = await maintenance.purge_conversations(
            project_id, days, types.SimpleNamespace(tenant_id="tenant", user_id="admin"),
        )
        assert result.deleted_conversations == (1 if days else 2)
        assert await _turn_count(factory, pinned_id) == 1
        assert await _turn_count(factory, foreign_id) == 1
        assert await _turn_count(factory, inactive.id) == 0
        async with factory() as db:
            remaining = set(await db.scalars(select(AgentConversation.id).where(
                AgentConversation.project_id == project_id,
            )))
            assert remaining == ({pinned_id, recent.id} if days else {pinned_id})


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["rest", "stream"])
@pytest.mark.parametrize("mode, committed", [("async", True), ("async", False), ("off", True)])
async def test_review_intent_survives_answer_commit_interruption(
    monkeypatch, tenant_schema_pool, caplog, stream, mode, committed,
):
    from tests.test_agent_stream import _collect_sse
    from tests.test_bug_6521_idempotent_reservation import _act_as, _answer, _owned_turn_store, _send, _turn

    async with _owned_turn_store(
        monkeypatch, tenant_schema_pool, "server", "retry", extra_tables=("agent_webhook_dlq",),
    ) as store:
        _act_as(monkeypatch, store.presences["server"])
        async with store.factory() as db:
            await db.execute(
                update(ProjectAgentConfig).values(
                    judge_mode=mode,
                    webhook_url="https://receiver.example/hooks/secret-token-44",
                    webhook_signing_secret=b"encrypted",
                    webhook_event_filters=["turn.completed", "turn.judge_blocked"],
                )
            )
            await db.commit()

        async def tenant_db(_tenant):
            async with store.factory() as db:
                yield db

        post = AsyncMock(return_value=(True, 204, None))
        monkeypatch.setattr(dispatcher, "get_tenant_db", tenant_db)
        monkeypatch.setattr(dispatcher, "_decrypt_secret", lambda _b: "signing-secret-value-44")
        monkeypatch.setattr(dispatcher, "_post_once", post)

        answer_sentinel = "available-sensitive-answer-44"

        async def answer(*, db, **kwargs):
            # The placeholder already committed. Interrupt only the answer transaction.
            real_commit = db.commit

            async def interrupt():
                if committed:
                    await real_commit()
                raise asyncio.CancelledError()

            db.commit = interrupt
            return _answer(answer_sentinel)

        run = AsyncMock(side_effect=answer)
        worker = AsyncMock()
        monkeypatch.setattr(conversations, "_judge_turn_background", worker)
        caplog.set_level("INFO", logger=conversations.__name__)
        if stream:
            await _send(monkeypatch, store, run, _KEY, stream=True)
        else:
            with pytest.raises(asyncio.CancelledError):
                await _send(monkeypatch, store, run, _KEY)

        turn_id = run.await_args.kwargs["turn_id"]
        await store.presences["server"].close()
        _act_as(monkeypatch, store.presences["retry"])
        async with store.factory() as db:
            assert await turn_ownership.close_abandoned_turns(db) == (0, 0)
        turn = await _turn(store, turn_id)
        # The committed answer stays, but its reviewer never received it: the
        # review ends as unknown instead of staying pending.
        unreviewed = mode == "async" and committed
        assert turn.judge_verdict == ("unknown" if unreviewed else None)
        assert turn.judge_reasoning == (conversations._REVIEW_NOT_STARTED if unreviewed else None)
        if committed:
            assert (turn.status, turn.answer_text) == ("ok", answer_sentinel)
            replay = await _send(monkeypatch, store, run, _KEY, stream=stream)
            if stream:
                result, = [e["data"] for e in _collect_sse(replay) if e["event"] == "turn.completed"]
                assert result["turn_id"] == str(turn_id)
                assert result["judge_pending"] is False
                assert result["answer_text"] == answer_sentinel
            else:
                assert (replay.id, replay.answer_text) == (turn_id, answer_sentinel)
        else:
            assert turn.status == "interrupted"
            assert turn.answer_text != answer_sentinel

        run.assert_awaited_once()
        worker.assert_not_called()
        post.assert_not_awaited()
        async with store.factory() as db:
            dlq_rows = (await db.scalars(select(AgentWebhookDlq))).all()
        assert dlq_rows == []

        states = [] if mode == "off" else ["pending", "failure_settled" if committed else "answer-aborted"]
        assert [r.getMessage() for r in caplog.records if "Agent async judge" in r.getMessage()] == [
            f"Agent async judge {state} tenant=tenant project={store.project.id} turn={turn_id}"
            for state in states
        ]
        webhook_logs = [
            r.getMessage() for r in caplog.records if r.getMessage().startswith("Agent webhook ")
        ]
        pending_webhooks = [m for m in webhook_logs if m.startswith("Agent webhook pending ")]
        assert len(pending_webhooks) == 1, webhook_logs
        webhook_ref = pending_webhooks[0].split("id=")[1].split()[0]
        assert pending_webhooks[0] == (
            f"Agent webhook pending id={webhook_ref} project={store.project.id} event=turn.completed "
            f"tenant=tenant conversation={store.conversation.id} turn={turn_id} candidate=true"
        )
        if committed:
            assert webhook_logs == [pending_webhooks[0]]
        else:
            assert webhook_logs == [
                pending_webhooks[0],
                f"Agent webhook source-aborted id={webhook_ref}",
            ]
        all_logs = "\n".join(r.getMessage() for r in caplog.records)
        for sensitive in (
            answer_sentinel,
            "receiver.example",
            "secret-token-44",
            "signing-secret-value-44",
        ):
            assert sensitive not in all_logs


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["rest", "stream"])
@pytest.mark.parametrize("committed", [True, False], ids=["committed", "aborted"])
async def test_sync_blocked_verdict_notification_intent_survives_commit_interruption(
    monkeypatch, tenant_schema_pool, caplog, stream, committed,
):
    from tests.test_bug_6521_idempotent_reservation import _act_as, _answer, _owned_turn_store, _send, _turn

    async with _owned_turn_store(
        monkeypatch,
        tenant_schema_pool,
        "server",
        extra_tables=("agent_webhook_dlq", "agent_cost_ledger"),
    ) as store:
        _act_as(monkeypatch, store.presences["server"])
        async with store.factory() as db:
            await db.execute(
                update(ProjectAgentConfig).values(
                    judge_mode="sync",
                    judge_block_visibility="opaque",
                    webhook_url="https://receiver.example/hooks/secret-token-55",
                    webhook_signing_secret=b"encrypted",
                    webhook_event_filters=["turn.completed", "turn.judge_blocked"],
                )
            )
            await db.commit()

        async def tenant_db(_tenant):
            async with store.factory() as db:
                yield db

        post = AsyncMock(return_value=(True, 204, None))
        monkeypatch.setattr(dispatcher, "get_tenant_db", tenant_db)
        monkeypatch.setattr(dispatcher, "_decrypt_secret", lambda _b: "signing-secret-value-55")
        monkeypatch.setattr(dispatcher, "_post_once", post)
        monkeypatch.setattr(
            "src.prompt.assembler.assemble_prompt",
            AsyncMock(
                return_value=types.SimpleNamespace(
                    system="system",
                    system_sections=[],
                    grounding_matches=None,
                    date_anchor=None,
                )
            ),
        )

        unreviewed_sentinel = "UNREVIEWED_SECRET_ANSWER_55"
        reasoning_sentinel = "PRIVATE_JUDGE_REASONING_55"
        run = AsyncMock(return_value=_answer(unreviewed_sentinel))

        async def judge_then_interrupt_verdict_commit(*, db, **kwargs):
            # Synchronous withholding: the initial judge_pending commit must
            # not emit any notification intent before the final verdict commit.
            assert not any(
                r.getMessage().startswith("Agent webhook pending ") for r in caplog.records
            )
            real_commit = db.commit

            async def interrupt_verdict():
                if committed:
                    await real_commit()
                raise asyncio.CancelledError()

            db.commit = interrupt_verdict
            return JudgeOutcome(
                verdict="fail",
                reasoning=reasoning_sentinel,
                metrics={"accuracy": 0.0},
            )

        monkeypatch.setattr(conversations, "run_judge", AsyncMock(side_effect=judge_then_interrupt_verdict_commit))
        caplog.set_level("INFO", logger=conversations.__name__)

        if stream:
            await _send(monkeypatch, store, run, _KEY, stream=True)
            if conversations._background_tasks:
                await asyncio.gather(*list(conversations._background_tasks), return_exceptions=True)
        else:
            with pytest.raises(asyncio.CancelledError):
                await _send(monkeypatch, store, run, _KEY, stream=False)

        turn_id = run.await_args.kwargs["turn_id"]
        turn = await _turn(store, turn_id)
        post.assert_not_awaited()
        async with store.factory() as db:
            assert (await db.scalars(select(AgentWebhookDlq))).all() == []

        webhook_logs = [
            r.getMessage() for r in caplog.records if r.getMessage().startswith("Agent webhook ")
        ]
        pending_logs = [m for m in webhook_logs if m.startswith("Agent webhook pending ")]
        aborted_ids = {
            m.split("id=")[1].split()[0]
            for m in webhook_logs
            if m.startswith("Agent webhook source-aborted ")
        }
        assert not any(
            m.startswith(("Agent webhook dispatch ended ", "Agent webhook skipped "))
            for m in webhook_logs
        )

        if committed:
            assert turn.status == "judge_blocked"
            assert turn.judge_verdict == "fail"
            assert unreviewed_sentinel not in (turn.answer_text or "")
            assert len(pending_logs) == 2, webhook_logs
            assert aborted_ids == set()
            events_seen = {}
            for line in pending_logs:
                ref = line.split("id=")[1].split()[0]
                event_name = line.split("event=")[1].split()[0]
                assert line == (
                    f"Agent webhook pending id={ref} project={store.project.id} event={event_name} "
                    f"tenant=tenant conversation={store.conversation.id} turn={turn_id} candidate=true"
                )
                events_seen[event_name] = ref
            assert set(events_seen) == {"turn.completed", "turn.judge_blocked"}
            assert len(set(events_seen.values())) == 2
        else:
            initial_refs = [m.split("id=")[1].split()[0] for m in pending_logs[:2]]
            assert len(initial_refs) == 2 and set(initial_refs).issubset(aborted_ids)
            if stream:
                assert turn.status == "judge_blocked"
                assert turn.judge_verdict == "unknown"
                assert unreviewed_sentinel not in (turn.answer_text or "")
                # Settlement committed a fresh fail-closed block with two fresh unmatched intents.
                assert len(pending_logs) == 4, webhook_logs
                settled_refs = {m.split("id=")[1].split()[0] for m in pending_logs[2:]}
                assert settled_refs.isdisjoint(aborted_ids)
            else:
                assert turn.status == "judge_pending"
                assert len(pending_logs) == 2, webhook_logs

        all_logs = "\n".join(r.getMessage() for r in caplog.records)
        for sensitive in (
            unreviewed_sentinel,
            reasoning_sentinel,
            "receiver.example",
            "secret-token-55",
            "signing-secret-value-55",
        ):
            assert sensitive not in all_logs


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [True, False], ids=["committed", "aborted"])
async def test_async_blocked_verdict_notification_intent_survives_commit_interruption(
    monkeypatch, tenant_schema_pool, caplog, committed,
):
    from tests.test_bug_6521_idempotent_reservation import _owned_turn_store, _turn

    async with _owned_turn_store(
        monkeypatch,
        tenant_schema_pool,
        "server",
        extra_tables=("agent_webhook_dlq", "agent_cost_ledger"),
    ) as store:
        unreviewed_sentinel = "UNREVIEWED_ASYNC_ANSWER_66"
        reasoning_sentinel = "PRIVATE_ASYNC_REASONING_66"
        async with store.factory() as db:
            await db.execute(
                update(ProjectAgentConfig).values(
                    judge_mode="async",
                    judge_block_visibility="opaque",
                    webhook_url="https://receiver.example/hooks/secret-token-66",
                    webhook_signing_secret=b"encrypted",
                    webhook_event_filters=["turn.judge_blocked"],
                )
            )
            turn = AgentTurn(
                conversation_id=store.conversation.id,
                turn_index=0,
                user_message="Revenue?",
                answer_text=unreviewed_sentinel,
                status="ok",
            )
            db.add(turn)
            await db.commit()
            turn_id = turn.id

        injected = False

        async def tenant_db(_tenant):
            nonlocal injected
            async with store.factory() as db:
                if not injected:
                    injected = True
                    real_commit = db.commit

                    async def interrupt_verdict():
                        if committed:
                            await real_commit()
                        raise asyncio.CancelledError()

                    db.commit = interrupt_verdict
                yield db

        post = AsyncMock(return_value=(True, 204, None))
        monkeypatch.setattr(conversations, "get_tenant_db", tenant_db)
        monkeypatch.setattr(dispatcher, "get_tenant_db", tenant_db)
        monkeypatch.setattr(dispatcher, "_decrypt_secret", lambda _b: "signing-secret-value-66")
        monkeypatch.setattr(dispatcher, "_post_once", post)
        monkeypatch.setattr(
            conversations,
            "run_judge",
            AsyncMock(
                return_value=JudgeOutcome(
                    verdict="fail",
                    reasoning=reasoning_sentinel,
                    metrics={"accuracy": 0.0},
                )
            ),
        )
        caplog.set_level("INFO", logger=conversations.__name__)

        with pytest.raises(asyncio.CancelledError):
            await conversations._judge_turn_background(
                caller_owner=("tenant_user", "analyst"),
                tenant_id="tenant",
                project_id=store.project.id,
                turn_id=turn_id,
                conversation_id=store.conversation.id,
                system_prompt="system",
                user_message="Revenue?",
                plan=None,
                answer_text=unreviewed_sentinel,
                sample_rows=None,
            )

        stored = await _turn(store, turn_id)
        post.assert_not_awaited()
        async with store.factory() as db:
            assert (await db.scalars(select(AgentWebhookDlq))).all() == []

        webhook_logs = [
            r.getMessage() for r in caplog.records if r.getMessage().startswith("Agent webhook ")
        ]
        pending_logs = [m for m in webhook_logs if m.startswith("Agent webhook pending ")]
        assert len(pending_logs) == 1, webhook_logs
        ref = pending_logs[0].split("id=")[1].split()[0]
        assert pending_logs[0] == (
            f"Agent webhook pending id={ref} project={store.project.id} event=turn.judge_blocked "
            f"tenant=tenant conversation={store.conversation.id} turn={turn_id} candidate=true"
        )
        if committed:
            assert stored.status == "judge_blocked"
            assert stored.judge_verdict == "fail"
            assert unreviewed_sentinel not in (stored.answer_text or "")
            assert webhook_logs == [pending_logs[0]]
        else:
            assert stored.status == "ok"
            assert stored.judge_verdict is None
            assert webhook_logs == [pending_logs[0], f"Agent webhook source-aborted id={ref}"]

        all_logs = "\n".join(r.getMessage() for r in caplog.records)
        for sensitive in (
            unreviewed_sentinel,
            reasoning_sentinel,
            "receiver.example",
            "secret-token-66",
            "signing-secret-value-66",
        ):
            assert sensitive not in all_logs
