"""Two-project PostgreSQL guards for scoped agent-service record loading."""
from __future__ import annotations

import os
import time
import types
import uuid
from contextlib import asynccontextmanager

import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.auth.middleware import CurrentEmbedUser, CurrentUser
from shared.db.models import (
    AgentConversation,
    AgentJudgeRubric,
    AgentTurn,
    AgentWebhookDlq,
    Model,
    Project,
    ProjectAgentConfig,
    UserAccessBinding,
)

from src.api import (
    agent_config as agent_config_api,
    conversations as conversations_api,
    rubrics as rubrics_api,
    webhooks as webhooks_api,
)
from src.sse.events import EventPublisher

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured"),
]


@asynccontextmanager
async def _isolated_session(pool):
    async with pool.schema(_DB_URL) as schema:
        engine = create_async_engine(
            _DB_URL,
            future=True,
            connect_args={"server_settings": {"search_path": schema}},
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            yield factory
        finally:
            await engine.dispose()


def _admin_user() -> CurrentUser:
    return CurrentUser(
        tenant_id="test",
        user_id="admin@example.com",
        email="admin@example.com",
        role="tenant_admin",
    )


async def _seed(db):
    ids: dict[str, uuid.UUID] = {}
    for suffix in ("a", "b"):
        pid = uuid.uuid4()
        mid = uuid.uuid4()
        conv_id = uuid.uuid4()
        turn_id = uuid.uuid4()
        rub_id = uuid.uuid4()
        dlq_id = uuid.uuid4()

        db.add(Project(id=pid, slug=f"ag-{suffix}-{pid.hex[:6]}", display_name=f"Project {suffix}"))
        await db.flush()
        db.add(ProjectAgentConfig(project_id=pid, enabled=True))
        db.add(Model(
            id=mid, project_id=pid, slug=f"agmod-{suffix}-{mid.hex[:6]}",
            display_name=f"Model {suffix}", seed=f"agseed-{suffix}",
        ))
        db.add(AgentConversation(
            id=conv_id, project_id=pid, caller_kind="tenant_user",
            caller_ref="admin@example.com",
        ))
        await db.flush()
        db.add(AgentTurn(
            id=turn_id, conversation_id=conv_id, turn_index=1,
            user_message=f"Question {suffix}",
        ))
        db.add(AgentJudgeRubric(
            id=rub_id, project_id=pid, name=f"Rubric {suffix}", sections=[],
        ))
        db.add(AgentWebhookDlq(
            id=dlq_id, project_id=pid, event_type="turn.completed", payload={},
        ))
        ids.update({
            f"project_{suffix}": pid, f"model_{suffix}": mid,
            f"conv_{suffix}": conv_id, f"turn_{suffix}": turn_id,
            f"rubric_{suffix}": rub_id, f"dlq_{suffix}": dlq_id,
        })
    await db.commit()
    return types.SimpleNamespace(**ids)


@pytest.mark.asyncio
async def test_agent_service_routes_exclude_foreign_rows_before_materialization(
    tenant_schema_pool, monkeypatch
):
    """Conversations, turns, rubrics, model context and webhook DLQ filter in SQL."""
    async with _isolated_session(tenant_schema_pool) as factory:
        async with factory() as seed_db:
            f = await _seed(seed_db)

        user = _admin_user()
        unknown = uuid.uuid4()

        async with factory() as db:
            loaded: list[object] = []
            event.listen(db.sync_session, "loaded_as_persistent", lambda _, row: loaded.append(row))

            async def _tenant_db(_tenant_id):
                yield db

            for mod in (agent_config_api, conversations_api, rubrics_api, webhooks_api):
                monkeypatch.setattr(mod, "get_tenant_db", _tenant_db)

            # Conversations and turns.
            conv_refusals = []
            for bad_conv in (f.conv_b, unknown):
                with pytest.raises(HTTPException) as exc:
                    await conversations_api.get_conversation(f.project_a, bad_conv, user)
                conv_refusals.append((exc.value.status_code, exc.value.detail))
            assert conv_refusals[0] == conv_refusals[1] == (404, "Conversation not found")
            assert not any(isinstance(r, AgentConversation) and r.id == f.conv_b for r in loaded)

            turn_refusals = []
            for bad_turn in (f.turn_b, unknown):
                with pytest.raises(HTTPException) as exc:
                    await conversations_api.submit_feedback(
                        f.project_a, f.conv_a, bad_turn,
                        conversations_api.FeedbackBody(vote="up"),
                        user,
                    )
                turn_refusals.append((exc.value.status_code, exc.value.detail))
            assert turn_refusals[0] == turn_refusals[1] == (404, "Turn not found")
            assert not any(isinstance(r, AgentTurn) and r.id == f.turn_b for r in loaded)

            # Rubrics.
            rub_refusals = []
            for bad_rub in (f.rubric_b, unknown):
                with pytest.raises(HTTPException) as exc:
                    await rubrics_api.get_rubric(f.project_a, bad_rub, user)
                rub_refusals.append((exc.value.status_code, exc.value.detail))
            assert rub_refusals[0] == rub_refusals[1] == (404, "Rubric not found")
            assert not any(isinstance(r, AgentJudgeRubric) and r.id == f.rubric_b for r in loaded)

            # Model context upsert.
            for bad_model in (f.model_b, unknown):
                with pytest.raises(HTTPException) as exc:
                    await agent_config_api.upsert_model_context(
                        f.project_a, bad_model,
                        agent_config_api.AgentModelContextUpsert(),
                        user,
                    )
                assert exc.value.status_code == 404
            assert not any(isinstance(r, Model) and r.id == f.model_b for r in loaded)

            # Webhook DLQ retry and discard.
            for bad_dlq in (f.dlq_b, unknown):
                with pytest.raises(HTTPException) as r_exc:
                    await webhooks_api.retry_dlq(f.project_a, bad_dlq, user)
                with pytest.raises(HTTPException) as d_exc:
                    await webhooks_api.discard_dlq(f.project_a, bad_dlq, user)
                assert (r_exc.value.status_code, r_exc.value.detail) == (404, "DLQ row not found")
                assert (d_exc.value.status_code, d_exc.value.detail) == (404, "DLQ row not found")
            assert not any(isinstance(r, AgentWebhookDlq) and r.id == f.dlq_b for r in loaded)

            # Warm-session isolation and positive controls.
            assert (await rubrics_api.get_rubric(f.project_b, f.rubric_b, user)).id == f.rubric_b
            with pytest.raises(HTTPException) as warm_exc:
                await rubrics_api.get_rubric(f.project_a, f.rubric_b, user)
            assert warm_exc.value.status_code == 404

            assert (await conversations_api.get_conversation(f.project_a, f.conv_a, user)).id == f.conv_a
            assert (await rubrics_api.get_rubric(f.project_a, f.rubric_a, user)).id == f.rubric_a


@pytest.mark.asyncio
async def test_same_project_conversation_ownership_filters_before_materialization(
    tenant_schema_pool, monkeypatch
):
    """Bug-13983 / Bug-19083 / Bug-19091: same-project non-owner and caller-kind mismatches never load ORM rows."""
    async with _isolated_session(tenant_schema_pool) as factory:
        async with factory() as seed_db:
            f = await _seed(seed_db)
            bob_conv_id = uuid.uuid4()
            bob_turn_id = uuid.uuid4()
            bob_embed_conv_id = uuid.uuid4()

            seed_db.add_all([
                UserAccessBinding(user_identity="alice@example.com", project_id=f.project_a, role="viewer"),
                UserAccessBinding(user_identity="bob@example.com", project_id=f.project_a, role="viewer"),
                AgentConversation(
                    id=bob_conv_id,
                    project_id=f.project_a,
                    caller_kind="tenant_user",
                    caller_ref="bob@example.com",
                    title="Bob private chat",
                ),
                AgentConversation(
                    id=bob_embed_conv_id,
                    project_id=f.project_a,
                    caller_kind="embed_user",
                    caller_ref="bob@example.com",
                    title="Bob embed chat",
                ),
            ])
            await seed_db.flush()
            seed_db.add(AgentTurn(
                id=bob_turn_id,
                conversation_id=bob_conv_id,
                turn_index=0,
                user_message="Bob question",
                answer_text="Bob answer",
                status="ok",
            ))
            await seed_db.commit()
            reservation = await conversations_api._reserve_turn(
                seed_db, bob_conv_id, user_message="stream probe", idempotency_key=None,
            )
            error_id, pending_id = uuid.uuid4(), uuid.uuid4()
            seed_db.add_all([
                AgentTurn(
                    id=error_id, conversation_id=bob_conv_id, turn_index=2,
                    user_message="timeout", status="error",
                    guardrail_actions=[{"reason": "router_wait_timeout"}],
                ),
                AgentTurn(
                    id=pending_id, conversation_id=bob_conv_id, turn_index=3,
                    user_message="pending", status="judge_pending", answer_text="held answer",
                ),
            ])
            await seed_db.commit()

        alice = CurrentUser(
            tenant_id="test", user_id="alice@example.com",
            email="alice@example.com", role="member", raw_token="alice-jwt",
        )
        bob = CurrentUser(
            tenant_id="test", user_id="bob@example.com",
            email="bob@example.com", role="member", raw_token="bob-jwt",
        )
        bob_embed = CurrentEmbedUser(
            tenant_id="test", user_id="bob@example.com",
            email="bob@example.com", project_ids=[str(f.project_a)],
            capabilities=["chat"],
        )
        bob_embed.raw_token = "embed-jwt"
        admin = _admin_user()
        unknown = uuid.uuid4()

        # Ordinary non-owner (Alice) and caller-kind mismatch (bob_embed) on Bob's tenant_user conversation.
        async with factory() as db:
            loaded: list[object] = []
            event.listen(db.sync_session, "loaded_as_persistent", lambda _, row: loaded.append(row))

            async def _tenant_db(_tenant_id):
                yield db

            monkeypatch.setattr(conversations_api, "get_tenant_db", _tenant_db)

            for caller in (alice, bob_embed):
                get_refusals = []
                for target_conv in (bob_conv_id, unknown):
                    with pytest.raises(HTTPException) as exc:
                        await conversations_api.get_conversation(f.project_a, target_conv, caller)
                    get_refusals.append((exc.value.status_code, exc.value.detail))
                assert get_refusals[0] == get_refusals[1] == (404, "Conversation not found")

                with pytest.raises(HTTPException) as exc:
                    await conversations_api.list_turns(f.project_a, bob_conv_id, caller)
                assert (exc.value.status_code, exc.value.detail) == (404, "Conversation not found")

                with pytest.raises(HTTPException) as exc:
                    await conversations_api.patch_conversation(
                        f.project_a, bob_conv_id,
                        conversations_api.ConversationPatch(title="Hijacked"),
                        caller,
                    )
                assert (exc.value.status_code, exc.value.detail) == (404, "Conversation not found")

                with pytest.raises(HTTPException) as exc:
                    await conversations_api.delete_conversation(f.project_a, bob_conv_id, caller)
                assert (exc.value.status_code, exc.value.detail) == (404, "Conversation not found")

                with pytest.raises(HTTPException) as exc:
                    await conversations_api.submit_feedback(
                        f.project_a, bob_conv_id, bob_turn_id,
                        conversations_api.FeedbackBody(vote="down", comment="unauthorized"),
                        caller,
                    )
                assert (exc.value.status_code, exc.value.detail) == (404, "Conversation not found")

                with pytest.raises(HTTPException) as exc:
                    await conversations_api.send_message(
                        f.project_a, bob_conv_id,
                        conversations_api.MessageSend(text="probe"),
                        BackgroundTasks(),
                        caller,
                    )
                assert (exc.value.status_code, exc.value.detail) == (404, "Conversation not found")

                with pytest.raises(HTTPException) as exc:
                    await conversations_api.send_message_stream(
                        f.project_a, bob_conv_id,
                        conversations_api.MessageSend(text="probe"),
                        caller,
                    )
                assert (exc.value.status_code, exc.value.detail) == (404, "Conversation not found")

            # Tenant user Bob cannot materialize an embed conversation with the same caller_ref.
            with pytest.raises(HTTPException) as exc:
                await conversations_api.get_conversation(f.project_a, bob_embed_conv_id, bob)
            assert (exc.value.status_code, exc.value.detail) == (404, "Conversation not found")

            assert not any(
                isinstance(r, AgentConversation) and r.id in (bob_conv_id, bob_embed_conv_id)
                for r in loaded
            )

        # Streaming worker fresh-session retrieval refuses foreign/mismatched owners before materialization.
        stream_loaded: list[object] = []

        async def _fresh_tenant_db(_tenant_id):
            async with factory() as fresh_db:
                event.listen(
                    fresh_db.sync_session,
                    "loaded_as_persistent",
                    lambda _, row: stream_loaded.append(row),
                )
                yield fresh_db

        monkeypatch.setattr(conversations_api, "get_tenant_db", _fresh_tenant_db)

        async def replay(owner, turn_id):
            publisher = EventPublisher()
            await conversations_api._replay_turn_into_publisher(
                "test", f.project_a, bob_conv_id, turn_id, publisher, caller_owner=owner,
            )
            return [(item.name, item.data) async for item in publisher.drain()]

        async def stream(owner):
            publisher = EventPublisher()
            await conversations_api._run_turn_into_publisher(
                tenant_id="test", project_id=f.project_a, conversation_id=bob_conv_id,
                turn_index=reservation.turn_index, turn_id=reservation.existing_turn_id,
                user_message="stream probe", jwt_token="probe-jwt", started=time.monotonic(),
                publisher=publisher, caller_owner=owner,
            )
            return [(item.name, item.data) async for item in publisher.drain()]

        for bad_owner in (
            ("embed_user", "alice@example.com"),
            ("embed_user", "bob@example.com"),
            ("tenant_user", "alice@example.com"),
        ):
            for turn_id in (bob_turn_id, error_id, pending_id):
                assert await replay(bad_owner, turn_id) == [
                    ("turn.error", {"reason": "turn_not_found"})
                ]
            async for fresh_db in _fresh_tenant_db("test"):
                with pytest.raises(HTTPException) as exc:
                    await conversations_api._serve_closed_turn(
                        fresh_db, f.project_a, bob_conv_id, bob_turn_id, owner=bad_owner,
                    )
                assert exc.value.status_code == 404
                assert await conversations_api._fail_closed_judge_block(
                    fresh_db, "test", f.project_a, pending_id,
                    conversation_id=bob_conv_id, caller_owner=bad_owner,
                ) is None
            await conversations_api._judge_turn_background(
                "test", f.project_a, bob_turn_id, bob_conv_id, "", "probe", None, "", None,
                caller_owner=bad_owner,
            )
            assert await stream(bad_owner) == [
                ("turn.error", {"reason": "conversation_not_found"})
            ]

        # A fresh settlement can also follow failure before the worker loaded its parent.
        for parent, caller in (
            (bob_conv_id, conversations_api._conversation_scope_owner(alice)),
            (f.conv_a, conversations_api._conversation_scope_owner(admin)),
        ):
            await conversations_api._settle_reserved_turn(
                "test", f.project_a, caller_owner=caller, conversation_id=parent,
                turn_id=reservation.existing_turn_id, turn_index=reservation.turn_index,
                started=time.monotonic(), usage_totals={"input": 0, "output": 0},
            )
        assert not any(
            isinstance(r, AgentTurn) or (isinstance(r, AgentConversation) and r.id == bob_conv_id)
            for r in stream_loaded
        )

        async with factory() as verify_db:
            persisted_conv = await verify_db.get(AgentConversation, bob_conv_id)
            assert persisted_conv.title == "Bob private chat"
            assert persisted_conv.deleted_at is None
            turns = (await verify_db.scalars(
                select(AgentTurn).where(AgentTurn.conversation_id == bob_conv_id)
                .order_by(AgentTurn.turn_index)
            )).all()
            assert [(t.id, t.status, t.answer_text) for t in turns] == [
                (bob_turn_id, "ok", "Bob answer"),
                (reservation.existing_turn_id, "streaming", None),
                (error_id, "error", None),
                (pending_id, "judge_pending", "held answer"),
            ]
            assert turns[0].user_feedback is None

        owner = conversations_api._conversation_scope_owner(bob)
        for allowed in (owner, conversations_api._conversation_scope_owner(admin)):
            [(name, data)] = await replay(allowed, bob_turn_id)
            assert name == "turn.completed" and data["answer_text"] == "Bob answer"
        [(name, data)] = await replay(owner, error_id)
        assert name == "turn.error" and "I stopped waiting" in data["detail"]
        [(name, data)] = await replay(owner, pending_id)
        assert name == "turn.completed" and data["judge_pending"]
        assert "held answer" not in str(data)

        async def fail_pipeline(**kwargs):
            raise RuntimeError("private failure")

        monkeypatch.setattr(conversations_api, "run_turn", fail_pipeline)
        events = await stream(owner)
        assert events[-1][0] == "turn.error" and "private failure" not in str(events)
        async with factory() as verify_db:
            settled = await verify_db.get(AgentTurn, reservation.existing_turn_id)
            assert settled.status == "error"
            assert settled.answer_text == conversations_api._INTERNAL_ERROR_ANSWER

        # Positive controls: actual owners (tenant + embed) and human tenant_admin retain access.
        async with factory() as pos_db:
            async def _pos_tenant_db(_tenant_id):
                yield pos_db

            monkeypatch.setattr(conversations_api, "get_tenant_db", _pos_tenant_db)

            assert (await conversations_api.get_conversation(f.project_a, bob_conv_id, bob)).id == bob_conv_id
            assert (await conversations_api.get_conversation(f.project_a, bob_embed_conv_id, bob_embed)).id == bob_embed_conv_id
            assert (await conversations_api.get_conversation(f.project_a, bob_conv_id, admin)).id == bob_conv_id
            assert (await conversations_api.get_conversation(f.project_a, bob_embed_conv_id, admin)).id == bob_embed_conv_id
