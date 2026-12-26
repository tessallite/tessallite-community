"""Tests for embed user conversation ownership and management API denial."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import uuid

import pytest
from fastapi import HTTPException

from shared.auth.middleware import (
    CurrentEmbedUser,
    CurrentServiceUser,
    CurrentUser,
    forbid_embed_user,
)
from shared.tests.scoped_records import scoped_scalar
from src.api.conversations import (
    ConversationCreate,
    _require_scoped_conversation,
    create_conversation,
)


pytestmark = pytest.mark.unit


def _make_scoped_db(
    project_id: uuid.UUID,
    caller_ref: str,
    *,
    caller_kind: str = "tenant_user",
):
    conv = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=project_id,
        caller_ref=caller_ref,
        caller_kind=caller_kind,
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=conv)
    db.scalar = AsyncMock(side_effect=scoped_scalar(db))
    return db, conv


class TestConversationOwnership:
    @pytest.mark.asyncio
    async def test_embed_user_can_access_own_conversation(self):
        project_id = uuid.uuid4()
        user = CurrentEmbedUser(
            user_id="viewer@customer.com", tenant_id="t", email="viewer@customer.com",
        )
        db, conv = _make_scoped_db(project_id, "viewer@customer.com", caller_kind="embed_user")
        loaded = await _require_scoped_conversation(db, project_id, conv.id, user)
        assert loaded is conv

    @pytest.mark.asyncio
    async def test_embed_user_blocked_from_other_conversation(self):
        project_id = uuid.uuid4()
        user = CurrentEmbedUser(
            user_id="viewer@customer.com", tenant_id="t", email="viewer@customer.com",
        )
        db, conv = _make_scoped_db(project_id, "other@customer.com", caller_kind="embed_user")
        with pytest.raises(HTTPException) as exc_info:
            await _require_scoped_conversation(db, project_id, conv.id, user)
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_tenant_admin_can_access_other_conversation_for_admin_surfaces(self):
        project_id = uuid.uuid4()
        user = CurrentUser(
            user_id="admin@tenant.com", tenant_id="t", email="admin@tenant.com",
            role="tenant_admin",
        )
        db, conv = _make_scoped_db(project_id, "other@tenant.com")
        loaded = await _require_scoped_conversation(db, project_id, conv.id, user)
        assert loaded is conv

    @pytest.mark.asyncio
    async def test_canonical_system_admin_can_access_other_conversation(self):
        project_id = uuid.uuid4()
        user = CurrentUser(
            user_id="sys@tessallite.io", tenant_id="__system__", email="sys@tessallite.io",
            role="system_admin",
        )
        db, conv = _make_scoped_db(project_id, "other@tenant.com")
        loaded = await _require_scoped_conversation(db, project_id, conv.id, user)
        assert loaded is conv

    @pytest.mark.asyncio
    async def test_service_principal_cannot_access_other_conversation_by_admin_role(self):
        project_id = uuid.uuid4()
        user = CurrentServiceUser(
            principal="pocket-refresh",
            tenant_id="t",
            role="system_admin",
            scopes=["query-router.pocket-refresh"],
        )
        db, conv = _make_scoped_db(project_id, "other@tenant.com")
        with pytest.raises(HTTPException) as exc_info:
            await _require_scoped_conversation(db, project_id, conv.id, user)
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_regular_user_blocked_from_other_conversation(self):
        project_id = uuid.uuid4()
        user = CurrentUser(
            user_id="viewer@tenant.com", tenant_id="t", email="viewer@tenant.com",
            role="member",
        )
        db, conv = _make_scoped_db(project_id, "other@tenant.com")
        with pytest.raises(HTTPException) as exc_info:
            await _require_scoped_conversation(db, project_id, conv.id, user)
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_regular_user_can_access_own_conversation(self):
        project_id = uuid.uuid4()
        user = CurrentUser(
            user_id="viewer@tenant.com", tenant_id="t", email="viewer@tenant.com",
            role="member",
        )
        db, conv = _make_scoped_db(project_id, "viewer@tenant.com")
        loaded = await _require_scoped_conversation(db, project_id, conv.id, user)
        assert loaded is conv

    @pytest.mark.asyncio
    async def test_embed_user_blocked_from_tenant_user_conversation(self):
        project_id = uuid.uuid4()
        user = CurrentEmbedUser(
            user_id="embed@customer.com", tenant_id="t", email="embed@customer.com",
        )
        db, conv = _make_scoped_db(project_id, "embed@customer.com")
        with pytest.raises(HTTPException) as exc_info:
            await _require_scoped_conversation(db, project_id, conv.id, user)
        assert exc_info.value.status_code == 404


class TestEmbedPersonaOverride:
    @pytest.mark.asyncio
    async def test_retired_project_persona_claim_is_not_silently_dropped(self):
        project_id = uuid.uuid4()
        user = CurrentEmbedUser(
            user_id="embed@customer.com", tenant_id="t", email="embed@customer.com",
            persona_id=str(uuid.uuid4()), project_persona_id=str(uuid.uuid4()),
            project_ids=[str(project_id)], capabilities=["chat"],
        )
        with pytest.raises(HTTPException) as failure:
            await create_conversation(project_id, ConversationCreate(), user)
        assert failure.value.status_code == 403
        assert "retired project persona" in failure.value.detail


class TestForbidEmbedUser:
    async def test_rejects_embed_user(self):
        user = CurrentEmbedUser(
            user_id="embed@customer.com", tenant_id="t", email="embed@customer.com",
        )
        with pytest.raises(HTTPException) as exc_info:
            await forbid_embed_user(user)
        assert exc_info.value.status_code == 403
        assert "management" in exc_info.value.detail.lower()

    async def test_allows_regular_user(self):
        user = CurrentUser(
            user_id="admin@tenant.com", tenant_id="t", email="admin@tenant.com",
            role="tenant_admin",
        )
        result = await forbid_embed_user(user)
        assert result is user


class TestRetiredPersonaApi:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["tenant_admin", "system_admin"])
    async def test_service_principal_cannot_enter_retired_persona_api(self, client, role):
        from src.main import app
        from src.auth.middleware import get_current_user
        app.dependency_overrides[get_current_user] = lambda: CurrentServiceUser(
            principal="service", tenant_id="t", role=role, scopes=["query-router.data-quality"],
        )
        response = await client.get(f"/api/v1/projects/{uuid.uuid4()}/agent/personas")
        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_human_admin_gets_retirement_message(self, client):
        response = await client.get(f"/api/v1/projects/{uuid.uuid4()}/agent/personas")
        assert response.status_code == 410
        assert "model-service" in response.json()["detail"]


class TestProjectScope:
    def test_empty_project_ids_denies_all(self):
        from uuid import uuid4
        from src.api.conversations import _enforce_project_scope
        user = CurrentEmbedUser(
            user_id="v", tenant_id="t", email="v",
            project_ids=[],
        )
        with pytest.raises(HTTPException) as exc_info:
            _enforce_project_scope(uuid4(), user)
        assert exc_info.value.status_code == 403

    def test_none_project_ids_allows_all(self):
        from uuid import uuid4
        from src.api.conversations import _enforce_project_scope
        user = CurrentEmbedUser(
            user_id="v", tenant_id="t", email="v",
            project_ids=None,
        )
        _enforce_project_scope(uuid4(), user)

    def test_scoped_project_ids_blocks_other(self):
        from uuid import UUID, uuid4
        from src.api.conversations import _enforce_project_scope
        allowed = str(uuid4())
        user = CurrentEmbedUser(
            user_id="v", tenant_id="t", email="v",
            project_ids=[allowed],
        )
        with pytest.raises(HTTPException) as exc_info:
            _enforce_project_scope(uuid4(), user)
        assert exc_info.value.status_code == 403

    def test_scoped_project_ids_allows_listed(self):
        from uuid import UUID
        from src.api.conversations import _enforce_project_scope
        pid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        user = CurrentEmbedUser(
            user_id="v", tenant_id="t", email="v",
            project_ids=[pid],
        )
        _enforce_project_scope(UUID(pid), user)

    def test_regular_user_bypasses_project_scope(self):
        from uuid import uuid4
        from src.api.conversations import _enforce_project_scope
        user = CurrentUser(
            user_id="admin", tenant_id="t", email="admin",
            role="tenant_admin",
        )
        _enforce_project_scope(uuid4(), user)


class TestCapabilityOnConversationEndpoints:
    async def test_query_only_token_blocked_from_chat(self):
        from shared.auth.middleware import require_capability
        dep = require_capability("chat")
        user = CurrentEmbedUser(
            user_id="v", tenant_id="t", email="v",
            capabilities=["query"],
        )
        with pytest.raises(HTTPException) as exc_info:
            await dep(user)
        assert exc_info.value.status_code == 403
        assert "chat" in exc_info.value.detail


@pytest.fixture
def scoped_chat(monkeypatch):
    from src.api import conversations

    project = uuid.uuid4()
    user = CurrentEmbedUser(user_id="viewer", tenant_id="t", email="viewer",
                            project_ids=[str(project)], capabilities=["chat"], model_ids=[])
    db, _ = _make_scoped_db(project, "viewer", caller_kind="embed_user")
    config = SimpleNamespace(enabled=True, show_thought_process=False, show_semantic_query=True,
                             show_physical_query=False, feedback_enabled=True, webhook_url="private")
    result = MagicMock()
    result.scalar_one_or_none.return_value = config
    db.execute.return_value = result

    async def sessions(tenant):
        yield db

    monkeypatch.setattr(conversations, "get_tenant_db", sessions)
    monkeypatch.setattr(conversations, "require_project_chat_access", AsyncMock())
    return project, user, db


@pytest.mark.asyncio
@pytest.mark.parametrize("create", [True, False])
async def test_embed_pin_requires_verified_model_scope(scoped_chat, create):
    from src.api.conversations import ConversationPatch, patch_conversation

    project, user, db = scoped_chat
    model = uuid.uuid4()
    with pytest.raises(HTTPException) as error:
        if create:
            await create_conversation(project, ConversationCreate(pinned_model_id=model), user)
        else:
            await patch_conversation(project, uuid.uuid4(), ConversationPatch(pinned_model_id=model), user)
    assert error.value.status_code == 403
    assert "model" in error.value.detail.lower()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_chat_settings_limit_fields_and_project(scoped_chat):
    from src.api.conversations import chat_display_settings

    project, user, _ = scoped_chat
    settings = await chat_display_settings(project, user)
    assert settings.model_dump() == {
        "enabled": True, "show_thought_process": False, "show_semantic_query": True,
        "show_physical_query": False, "feedback_enabled": True,
    }
    with pytest.raises(HTTPException) as error:
        await chat_display_settings(uuid.uuid4(), user)
    assert error.value.status_code == 403
