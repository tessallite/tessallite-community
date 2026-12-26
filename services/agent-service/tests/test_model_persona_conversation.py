"""Bug-10170: the real Excel create payload reaches model-persona authority."""
import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException

from shared.db.models import AgentConversation, Model
from src.api import conversations, model_personas
from src.exec.query import execute_query
from src.tools.spec import QueryToolCall
from .conftest import async_gen_from, make_mock_db


MODEL = UUID('11111111-1111-4111-8111-111111111111')
PERSONA = UUID('22222222-2222-4222-8222-222222222222')
PROJECT_PERSONA = UUID('33333333-3333-4333-8333-333333333333')


def excel_payload(persona_id):
    """The body the Excel add-in posts to create a conversation.

    Bug-10226: this used to run the add-in's TypeScript under ``node`` from
    the agent suite, which needs the add-in toolchain in the agent CI job. The
    add-in side of the contract is now pinned in its own suite
    (excel-plugin/src/__tests__/excelChatAdapter.test.ts, "sends exactly the
    model-persona create contract the agent validates"); this is the same
    shape. Change both sides together.
    """
    return {'pinned_model_id': str(MODEL), 'persona_id': str(persona_id)}


@pytest.mark.asyncio
@pytest.mark.parametrize('selected,allowed', [(PERSONA, True), (PROJECT_PERSONA, False)])
async def test_excel_create_validates_model_identity_with_authority(auth, selected, allowed):
    project = uuid4()
    auth.raw_token = 'test-caller-token'
    payload = excel_payload(selected)
    assert payload == {'pinned_model_id': str(MODEL), 'persona_id': str(selected)}
    db = make_mock_db()
    model = Model(id=MODEL, project_id=project, slug='sales', display_name='Sales')
    db.execute.return_value.scalar_one_or_none.return_value = model

    async def refresh(conv):
        conv.id = uuid4()
        conv.started_at = conv.last_active_at = datetime.now(timezone.utc)
        conv.requires_persona_reselection = False
    db.refresh.side_effect = refresh
    requests = []

    def authority(request):
        requests.append(request)
        assert request.headers['authorization'] == 'Bearer test-caller-token'
        assert request.url.path == f'/api/v1/projects/{project}/models/{MODEL}/measures'
        assert request.url.params['deployed_only'] == 'true'
        assert request.url.params['persona_id'] == str(selected)
        return httpx.Response(200, json=[]) if allowed else httpx.Response(403)

    authority_client = httpx.AsyncClient(transport=httpx.MockTransport(authority))
    def discard(coro):
        coro.close()
    with patch.object(conversations, 'get_tenant_db', async_gen_from(db)), \
         patch.object(conversations, '_require_project_access_and_agent', AsyncMock()), \
         patch.object(conversations, '_spawn_background', side_effect=discard), \
         patch.object(model_personas.httpx, 'AsyncClient', return_value=authority_client):
        body = conversations.ConversationCreate(**payload)
        if allowed:
            result = await conversations.create_conversation(project, body, auth)
            assert result.persona_id == PERSONA
            assert result.model_personas == {str(MODEL): str(PERSONA)}
            saved = db.add.call_args.args[0]
            assert saved.legacy_project_persona_id is None
            db.commit.assert_awaited_once()
        else:
            with pytest.raises(HTTPException) as failure:
                await conversations.create_conversation(project, body, auth)
            assert failure.value.status_code == 403
            db.commit.assert_not_awaited()
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_persona_verification_overlaps_independent_models_and_checks_each_choice(monkeypatch):
    project = uuid4()
    allowed_model, refused_model = uuid4(), uuid4()
    choices = {str(allowed_model): str(PERSONA), str(refused_model): str(uuid4())}
    allowed_started = asyncio.Event()
    refused_started = asyncio.Event()
    requests = []

    async def authority(request):
        model = request.url.path.split("/")[-2]
        requests.append((model, request.url.params["persona_id"]))
        assert request.url.path == f"/api/v1/projects/{project}/models/{model}/measures"
        assert request.headers["authorization"] == "Bearer caller"
        assert request.url.params["deployed_only"] == "true"
        if model == str(allowed_model):
            allowed_started.set()
            await refused_started.wait()
            return httpx.Response(200, json=[{"name": "revenue"}])
        assert model == str(refused_model)
        await allowed_started.wait()
        refused_started.set()
        return httpx.Response(403)

    settings = SimpleNamespace(MODEL_SERVICE_URL="http://model-service", TENANT_DB_POOL_SIZE=2)
    monkeypatch.setattr(model_personas, "get_settings", lambda: settings)
    client = httpx.AsyncClient(transport=httpx.MockTransport(authority))
    monkeypatch.setattr(model_personas.httpx, "AsyncClient", lambda **_: client)
    with pytest.raises(HTTPException) as refused:
        await asyncio.wait_for(model_personas.validate_model_personas(project, choices, "caller"), 2)
    assert refused.value.status_code == 403
    assert sorted(requests) == sorted(choices.items())


@pytest.mark.asyncio
async def test_execute_selects_each_models_override_and_leaves_other_defaults():
    second = uuid4()
    db = make_mock_db()
    db.get = AsyncMock(side_effect=lambda _entity, mid: SimpleNamespace(id=mid, slug='sales'))
    db.execute.return_value.all.return_value = []
    requests = []
    def router(request):
        body = json.loads(request.content)
        requests.append(body)
        return httpx.Response(200, json={'rows':[{'revenue': 42}], 'columns':['revenue']})
    for mid in [MODEL, second]:
        client = httpx.AsyncClient(transport=httpx.MockTransport(router))
        with patch('src.exec.query.httpx.AsyncClient', return_value=client):
            result = await execute_query(
                db, QueryToolCall(model_id=str(mid), measures=['revenue'], dimensions=[], where=[], having=[], sort=[], limit=100),
                'caller', allowed_model_ids=[MODEL, second],
                model_personas={str(MODEL):str(PERSONA)},
            )
        assert result.rows == [{'revenue':42}]
    assert requests[0]['persona_id'] == str(PERSONA)
    assert 'persona_id' not in requests[1]


def test_legacy_scope_remains_blocked_after_old_fk_was_cleared():
    conv = AgentConversation(model_personas={}, requires_persona_reselection=True)
    with pytest.raises(HTTPException, match='retired project persona'):
        model_personas.require_model_persona_conversation(conv)


def test_clearing_model_cannot_attach_persona_to_previous_model():
    body = conversations.ConversationPatch(pinned_model_id=None, persona_id=PERSONA)
    with pytest.raises(HTTPException):
        model_personas.selected_model_personas(body, pinned_model_id=MODEL)


@pytest.mark.asyncio
@pytest.mark.parametrize('method,suffix', [('GET',''), ('POST',''), ('GET','/old'), ('PATCH','/old'), ('DELETE','/old')])
async def test_project_persona_api_is_retired(client, method, suffix):
    suffix = '/' + str(PROJECT_PERSONA) if suffix else ''
    response = await client.request(method, f'/api/v1/projects/{uuid4()}/agent/personas{suffix}')
    assert response.status_code == 410
    assert 'model-service' in response.json()['detail']

@pytest.mark.asyncio
async def test_current_groups_reach_query_owner_with_each_models_persona():
    second, home_group, other_group = uuid4(), uuid4(), uuid4()
    db = make_mock_db()
    db.get = AsyncMock(return_value=SimpleNamespace(id=MODEL, slug="sales"))
    db.execute.return_value.all.return_value = []
    seen = []
    def router(request):
        seen.append(json.loads(request.content))
        assert request.headers["authorization"] == "Bearer caller"
        return httpx.Response(200, json={"rows": [{"revenue": 42}], "columns": ["revenue"]})
    client = httpx.AsyncClient(transport=httpx.MockTransport(router))
    with patch("src.exec.query.httpx.AsyncClient", return_value=client):
        result = await execute_query(
            db, QueryToolCall(model_id=str(MODEL), measures=["revenue"], dimensions=[], where=[], having=[], sort=[], limit=100),
            "caller", allowed_model_ids=[MODEL, second],
            model_personas={str(MODEL): str(PERSONA), str(second): "foreign-persona"},
            model_fact_groups={str(MODEL): str(home_group), str(second): str(other_group)},
        )
    assert result.rows == [{"revenue": 42}]
    assert seen[0]["persona_id"] == str(PERSONA)
    assert seen[0]["fact_group_id"] == str(home_group)
    assert seen[0]["model_personas"] == {str(second): "foreign-persona"}
    assert seen[0]["model_fact_groups"] == {str(second): str(other_group)}


def test_turn_group_context_cannot_override_persisted_personas_or_conflict():
    group = uuid4()
    conv = SimpleNamespace(pinned_model_id=MODEL, model_personas={str(MODEL): str(PERSONA)})
    body = conversations.MessageSend(text="query", fact_group_id=group,
                                    expected_model_id=MODEL,
                                    expected_model_personas={MODEL: PERSONA})
    scope = conversations._turn_working_scope(body, conv)
    assert scope["model_personas"] == conv.model_personas
    assert scope["model_fact_groups"] == {str(MODEL): str(group)}
    assert conversations._turn_working_scope(conversations.MessageSend(text="query"), conv) is None
    for wrong in [
        conversations.MessageSend(text="query", expected_model_id=uuid4()),
        conversations.MessageSend(text="query", expected_model_personas={MODEL: uuid4()}),
        conversations.MessageSend(text="query", fact_group_id=group, model_fact_groups={MODEL: uuid4()}),
    ]:
        with pytest.raises(HTTPException):
            conversations._turn_working_scope(wrong, conv)
    with pytest.raises(HTTPException):
        conversations._turn_working_scope(body, SimpleNamespace(pinned_model_id=None, model_personas={}))

def test_automatic_turn_preconditions_capture_persisted_authority_without_persisting_groups_on_conversation():
    conv = SimpleNamespace(pinned_model_id=MODEL, model_personas={str(MODEL): str(PERSONA)})
    body = conversations.MessageSend(text="automatic", expected_model_id=MODEL,
        expected_model_personas={MODEL: PERSONA})
    scope = conversations._turn_working_scope(body, conv)
    assert scope == {"model_fact_groups": {}, "model_personas": {str(MODEL): str(PERSONA)}, "pinned_model_id": str(MODEL)}
    assert conversations._turn_working_scope(conversations.MessageSend(text="legacy automatic"), conv) is None
    assert not hasattr(conv, "model_fact_groups")


def test_a_retried_send_replays_only_a_turn_of_the_same_working_context():
    """Bug-11321: no receipt is looked up. A stored turn is returned for a
    retried send only when it was answered in the same working context."""
    scope = {"model_fact_groups": {str(MODEL): str(uuid4())}, "model_personas": {}, "pinned_model_id": str(MODEL)}
    same = SimpleNamespace(status="ok", semantic_query={"model_id": str(MODEL), "working_scope": scope}, llm_plan={})
    conversations._require_matching_turn_scope(same, scope)
    historical = SimpleNamespace(status="ok", semantic_query={"tool": "evaluate_kpi", "model_id": str(MODEL)}, llm_plan={})
    with pytest.raises(HTTPException, match="different working context"):
        conversations._require_matching_turn_scope(historical, scope)
    # A Stop that reserved the key first holds no answer: the send replays it.
    conversations._require_matching_turn_scope(SimpleNamespace(status="cancelled", semantic_query=None), scope)
    stopped_elsewhere = SimpleNamespace(status="cancelled", semantic_query={"working_scope": {"model_personas": {}}})
    with pytest.raises(HTTPException, match="different working context"):
        conversations._require_matching_turn_scope(stopped_elsewhere, scope)
    assert not hasattr(conversations, "_require_current_scoped_replay")
