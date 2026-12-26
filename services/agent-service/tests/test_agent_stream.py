"""Tests for SSE streaming endpoint (G-10)."""
from __future__ import annotations

import asyncio
import json
import types
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
import httpx

from src.main import app
from src.auth.middleware import CurrentUser, get_current_user
from src.sse.events import EventPublisher, format_raw
from .conftest import async_gen_from, make_mock_db

TEST_TENANT = "stream-tenant"
TEST_PROJECT_ID = uuid.uuid4()
TEST_CONV_ID = uuid.uuid4()


def _override_user():
    return CurrentUser(
        user_id="user@test.com",
        tenant_id=TEST_TENANT,
        email="user@test.com",
        role="tenant_admin",
    )


def _make_db_with_conv():
    db = make_mock_db()
    conv = types.SimpleNamespace(
        id=TEST_CONV_ID,
        project_id=TEST_PROJECT_ID,
        deleted_at=None,
        model_personas={},
    )
    db.get = AsyncMock(return_value=conv)
    db.scalar.return_value = -1
    return db


def _collect_sse(text: str) -> list[dict]:
    """Parse SSE response body into list of {'event': name, 'data': dict}."""
    events = []
    current_event: str | None = None
    for line in text.splitlines():
        if line.startswith("event:"):
            current_event = line[6:].strip()
        elif line.startswith("data:"):
            raw = line[5:].strip()
            if raw:
                try:
                    events.append({"event": current_event, "data": json.loads(raw)})
                except json.JSONDecodeError:
                    pass
            current_event = None
    return events


def test_stream_preserves_typed_values_and_refuses_unrecognised_objects():
    instant = datetime(2026, 3, 4, 5, 6, tzinfo=timezone.utc)
    frame = format_raw("result", {
        "id": TEST_CONV_ID, "at": instant,
        "rows": [[Decimal("12345678901234567.89"), Decimal("1.25"), None]],
    })
    assert _collect_sse(frame)[0]["data"] == {
        "id": str(TEST_CONV_ID), "at": "2026-03-04T05:06:00+00:00",
        "rows": [["12345678901234567.89", 1.25, None]],
    }
    with pytest.raises(TypeError):
        format_raw("result", {"rows": [[types.SimpleNamespace(isoformat=lambda: "unknown")]]})
    for value in (Decimal("NaN"), float("inf")):
        with pytest.raises(ValueError):
            format_raw("result", {"rows": [[value]]})


@pytest.mark.asyncio
async def test_stream_endpoint_returns_event_stream_content_type():
    """POST /messages/stream must respond with text/event-stream."""
    db = _make_db_with_conv()
    app.dependency_overrides[get_current_user] = _override_user

    async def fake_run(**kwargs):
        pub: EventPublisher = kwargs["publisher"]
        await pub.emit("turn.started", turn_index=0)
        await pub.close()

    with (
        patch("src.api.conversations._run_turn_into_publisher", side_effect=fake_run),
        patch("src.api.conversations.get_tenant_db", async_gen_from(db)),
        patch("src.api.conversations._require_project_access_and_agent", new_callable=AsyncMock),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.post(
                f"/api/v1/projects/{TEST_PROJECT_ID}"
                f"/agent/conversations/{TEST_CONV_ID}/messages/stream",
                json={"text": "hello"},
            )

    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers.get("content-type", "")

    app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_stream_narration_delta_events_accumulate():
    """narration.delta events should be emitted one per token."""
    db = _make_db_with_conv()
    app.dependency_overrides[get_current_user] = _override_user
    tokens = ["The ", "answer ", "is ", "42."]

    async def fake_run(**kwargs):
        pub: EventPublisher = kwargs["publisher"]
        await pub.emit("turn.started", turn_index=0)
        for tok in tokens:
            await pub.emit("narration.delta", text=tok)
        await pub.emit(
            "turn.completed",
            turn_id=str(uuid.uuid4()),
            status="ok",
            latency_ms=100,
            answer_text="".join(tokens),
            citations=[],
        )
        await pub.close()

    with (
        patch("src.api.conversations._run_turn_into_publisher", side_effect=fake_run),
        patch("src.api.conversations.get_tenant_db", async_gen_from(db)),
        patch("src.api.conversations._require_project_access_and_agent", new_callable=AsyncMock),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.post(
                f"/api/v1/projects/{TEST_PROJECT_ID}"
                f"/agent/conversations/{TEST_CONV_ID}/messages/stream",
                json={"text": "what is the answer?"},
            )

    events = _collect_sse(resp.text)
    delta_texts = [e["data"]["text"] for e in events if e.get("event") == "narration.delta"]
    assert delta_texts == tokens

    app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_stream_ends_with_closed_sentinel():
    """Stream body must contain the turn.stream.closed sentinel line."""
    db = _make_db_with_conv()
    app.dependency_overrides[get_current_user] = _override_user

    async def fake_run(**kwargs):
        pub: EventPublisher = kwargs["publisher"]
        await pub.emit(
            "turn.completed",
            turn_id=str(uuid.uuid4()),
            status="ok",
            latency_ms=50,
            answer_text="done",
            citations=[],
        )
        await pub.close()

    with (
        patch("src.api.conversations._run_turn_into_publisher", side_effect=fake_run),
        patch("src.api.conversations.get_tenant_db", async_gen_from(db)),
        patch("src.api.conversations._require_project_access_and_agent", new_callable=AsyncMock),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.post(
                f"/api/v1/projects/{TEST_PROJECT_ID}"
                f"/agent/conversations/{TEST_CONV_ID}/messages/stream",
                json={"text": "done?"},
            )

    assert "turn.stream.closed" in resp.text

    app.dependency_overrides.pop(get_current_user, None)

@pytest.mark.asyncio
async def test_current_turn_groups_are_reserved_and_forwarded_without_replacing_persisted_personas():
    from src.api import conversations
    from src.api import model_personas
    project, home, foreign, persona, foreign_persona, home_group, foreign_group = [uuid.uuid4() for _ in range(7)]
    db = make_mock_db()
    choices = {str(home): str(persona), str(foreign): str(foreign_persona)}
    conv = types.SimpleNamespace(id=TEST_CONV_ID, project_id=project, pinned_model_id=home,
        persona_id=persona, model_personas=choices, deleted_at=None)
    db.get.return_value = conv
    db.scalar.return_value = -1
    captured = {}
    async def finish(**kwargs):
        captured.update(kwargs)
        await kwargs["publisher"].emit("turn.completed", status="refused", answer_text="test outcome")
        await kwargs["publisher"].close()
    user = _override_user()
    user.raw_token = "caller"
    app.dependency_overrides[get_current_user] = lambda: user
    real_client = httpx.AsyncClient
    def persona_owner(request):
        assert request.headers["authorization"] == "Bearer caller"
        assert request.url.params["persona_id"] in choices.values()
        return httpx.Response(200, json=[])
    def client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=httpx.MockTransport(persona_owner))
    try:
        async with real_client(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as caller:
            with patch.object(conversations, "get_tenant_db", async_gen_from(db)), \
                 patch.object(conversations, "_require_project_access_and_agent", AsyncMock()), \
                 patch.object(conversations, "_run_turn_into_publisher", side_effect=finish), \
                 patch.object(model_personas.httpx, "AsyncClient", client):
                response = await caller.post(f"/api/v1/projects/{project}/agent/conversations/{TEST_CONV_ID}/messages/stream",
                    json={"text": "question", "fact_group_id": str(home_group),
                        "model_fact_groups": {str(foreign): str(foreign_group)},
                        "expected_model_id": str(home), "expected_model_personas": choices},
                    headers={"Idempotency-Key": "scoped-send"})
        assert response.status_code == 200
        expected = {"model_fact_groups": {str(home): str(home_group), str(foreign): str(foreign_group)},
            "model_personas": choices, "pinned_model_id": str(home)}
        assert captured["working_scope"] == expected
        placeholder = db.add.call_args.args[0]
        assert placeholder.semantic_query == {"working_scope": expected}
        assert placeholder.idempotency_key == "scoped-send"
        assert conv.model_personas == choices and not hasattr(conv, "model_fact_groups")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "deleted"), [
    ("context_changed", False), ("agent_disabled", False),
    ("conversation_not_found", False), ("conversation_not_found", True),
])
async def test_execution_refusal_settles_only_existing_reservations(reason, deleted):
    import time
    from src.api import conversations
    home, persona, group = [uuid.uuid4() for _ in range(3)]
    scope = {"model_fact_groups": {str(home): str(group)}, "model_personas": {str(home): str(persona)}, "pinned_model_id": str(home)}
    db, error_db = make_mock_db(), make_mock_db()
    db.execute.return_value.scalar_one_or_none.return_value = types.SimpleNamespace(enabled=reason != "agent_disabled")
    db.get.return_value = types.SimpleNamespace(project_id=TEST_PROJECT_ID, pinned_model_id=home, model_personas={})
    turn_id = uuid.uuid4()
    placeholder = types.SimpleNamespace(id=turn_id, status="streaming", answer_text=None)
    error_db.get.return_value = db.get.return_value
    settled = reason != "conversation_not_found"
    if deleted:
        db.get.return_value.deleted_at = time.time()
    elif not settled:
        db.get.return_value = None
    error_db.execute.return_value.scalar_one_or_none.return_value = placeholder
    count = 0
    async def sessions(_tenant):
        nonlocal count
        count += 1
        yield db if count == 1 else error_db
    publisher = EventPublisher()
    with patch.object(conversations, "get_tenant_db", sessions), \
         patch.object(conversations, "run_turn", AsyncMock()) as pipeline, \
         patch.object(conversations, "reconcile_budget_reservation", AsyncMock()):
        await conversations._run_turn_into_publisher(
            tenant_id=TEST_TENANT, project_id=TEST_PROJECT_ID, conversation_id=TEST_CONV_ID,
            turn_index=0, user_message="question", jwt_token="caller", started=time.monotonic(),
            caller_owner=None,
            publisher=publisher, working_scope=scope, turn_id=turn_id)
    pipeline.assert_not_awaited()
    expected = {"reason": reason}
    if settled:
        assert placeholder.status == "error"
        assert conversations._safe_persisted_error_answer(placeholder) == conversations.public_error_message(reason)
        error_db.commit.assert_awaited_once()
        expected["turn_id"] = str(turn_id)
    else:
        assert placeholder.status == "streaming"
        error_db.commit.assert_not_awaited()
    events = [event async for event in publisher.drain()]
    assert [event.data for event in events if event.name == "turn.error"] == [expected]
    if settled:
        placeholder.conversation_id = TEST_CONV_ID
        conversation = db.get.return_value
        db.get = AsyncMock(side_effect=lambda model, key:
                           placeholder if model is conversations.AgentTurn else conversation)
        replay = EventPublisher()
        with patch.object(conversations, "get_tenant_db", async_gen_from(db)):
            await conversations._replay_turn_into_publisher(
                TEST_TENANT, TEST_PROJECT_ID, TEST_CONV_ID, turn_id, replay, caller_owner=None,
            )
        assert [event.data async for event in replay.drain() if event.name == "turn.error"] == [expected]


@pytest.mark.asyncio
async def test_disconnect_leaves_the_server_turn_running(monkeypatch):
    """Losing the subscriber must not cancel execution or review."""
    from src.api import conversations
    from fastapi import HTTPException

    monkeypatch.setattr(conversations.get_settings(), "BACKGROUND_TASK_MAX_ENTRIES", 1)
    db = _make_db_with_conv()
    judged, ended = asyncio.Event(), asyncio.Event()
    result = {}

    async def fake_run(**kwargs):
        try:
            await kwargs["publisher"].emit("turn.started", turn_index=0)
            await judged.wait()
            result["outcome"] = "finished"
        except asyncio.CancelledError:
            result["outcome"] = "cancelled"
            raise
        finally:
            ended.set()

    with (
        patch.object(conversations, "_run_turn_into_publisher", side_effect=fake_run),
        patch.object(conversations, "get_tenant_db", async_gen_from(db)),
        patch.object(conversations, "_require_project_access_and_agent", new_callable=AsyncMock),
    ):
        response = await conversations.send_message_stream(
            TEST_PROJECT_ID, TEST_CONV_ID, conversations.MessageSend(text="q"),
            current_user=_override_user(), idempotency_key=None,
        )
        chunks: list[str] = []

        async def client():
            async for chunk in response.body_iterator:
                chunks.append(chunk)

        async def until_started():
            while not any("turn.started" in chunk for chunk in chunks):
                await asyncio.sleep(0)

        reader = asyncio.create_task(client())
        await asyncio.wait_for(until_started(), 1)
        # The sole stream slot is occupied. A second request must leave no
        # orphan placeholder. Nested work still runs without a second slot.
        commits = db.commit.await_count
        with pytest.raises(HTTPException) as refused:
            await conversations.send_message_stream(
                TEST_PROJECT_ID, TEST_CONV_ID, conversations.MessageSend(text="second"),
                current_user=_override_user(), idempotency_key=None,
            )
        assert refused.value.status_code == 429
        assert db.commit.await_count == commits
        owners = []

        async def nested():
            owners.append(asyncio.current_task())

        await conversations._start_judge(nested())
        assert owners == [asyncio.current_task()]
        reader.cancel()  # the connection drops
        try:
            await reader
        except asyncio.CancelledError:
            pass
        judged.set()
        await asyncio.wait_for(ended.wait(), 1)

    assert result["outcome"] == "finished"


@pytest.mark.asyncio
async def test_full_stream_replays_only_matching_keys_without_claiming_stale_work(monkeypatch):
    from datetime import timedelta
    from fastapi import HTTPException
    from src.api import conversations
    from .test_bug_8290_judge_pending_lifecycle import _cfg, _turn

    monkeypatch.setattr(conversations.get_settings(), "BACKGROUND_TASK_MAX_ENTRIES", 1)
    db = _make_db_with_conv()
    db.get.return_value.persona_id = None
    turn = _turn("ok")
    turn.conversation_id = TEST_CONV_ID
    replay_db = make_mock_db()
    replay_db.execute.return_value.scalar_one_or_none.return_value = _cfg()
    replay_db.get = AsyncMock(side_effect=lambda model, key:
                              turn if model is conversations.AgentTurn else db.get.return_value)

    async def sessions(tenant):
        yield db if asyncio.current_task() is caller else replay_db

    async def retry(key="same"):
        return await conversations.send_message_stream(
            TEST_PROJECT_ID, TEST_CONV_ID, conversations.MessageSend(text="q"),
            current_user=_override_user(), idempotency_key=key,
        )

    caller = asyncio.current_task()
    with (
        patch.object(conversations, "get_tenant_db", sessions),
        patch.object(conversations, "_require_project_access_and_agent", AsyncMock()),
        patch.object(conversations, "join_turn", AsyncMock()) as join,
        conversations._admission.reserve() as occupied,
    ):
        assert occupied
        db.execute.return_value.scalar_one_or_none.return_value = turn
        for state in ("ok", "judge_pending"):
            turn.status = state
            response = await retry()
            frames = _collect_sse("".join([chunk async for chunk in response.body_iterator]))
            answer, = [e["data"] for e in frames if e["event"] == "turn.completed"]
            assert answer["turn_id"] == str(turn.id)
            assert answer["judge_pending"] == (state == "judge_pending")
            assert (answer["answer_text"] == turn.answer_text) == (state == "ok")
        turn.semantic_query = {"working_scope": {"model_personas": {"a": "b"}}}
        with pytest.raises(HTTPException) as conflict:
            await retry()
        assert conflict.value.status_code == 409
        turn.semantic_query = None
        turn.status = "streaming"
        turn.created_at = datetime.now(timezone.utc) - timedelta(hours=1)
        for key, found in [("same", turn), ("new", None)]:
            db.execute.return_value.scalar_one_or_none.return_value = found
            with pytest.raises(HTTPException) as busy:
                await retry(key)
            assert busy.value.status_code == 429
        db.add.assert_not_called()
        db.commit.assert_not_awaited()
        join.assert_not_awaited()
