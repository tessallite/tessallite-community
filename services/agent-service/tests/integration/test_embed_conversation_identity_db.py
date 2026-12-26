"""Conversation ownership remains separate from an embed display label."""
from __future__ import annotations

import os
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.auth.middleware import CurrentUser, _build_user_from_payload
from shared.db.models import AgentConversation, Project, ProjectAgentConfig, UserAccessBinding
from scripts import migrate_embed_conversation_identity as migration
from src.api import conversations

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="requires an explicit disposable database"),
]


@pytest.mark.parametrize("subject", ["viewer@example.test", "x" * 255])
async def test_embed_history_repair_preserves_tenant_and_human_isolation(monkeypatch, tenant_schema_pool, subject):
    project_id = uuid4()
    user = _build_user_from_payload({
        "sub": subject, "tenant_id": "embed-history", "aud": "embed",
        "project_ids": [str(project_id)], "capabilities": ["chat"],
    })
    renewed = _build_user_from_payload({
        "sub": subject, "tenant_id": "embed-history", "aud": "embed",
        "project_ids": [str(project_id)], "capabilities": ["chat"],
        "jti": str(uuid4()),
    })
    tables = ("agent_conversations", "project_agent_configs", "user_access_bindings")
    async with tenant_schema_pool.schema(_DB_URL, tables=tables) as schema, tenant_schema_pool.schema(_DB_URL, tables=tables) as foreign_schema:
        engine = create_async_engine(
            _DB_URL, connect_args={"server_settings": {"search_path": schema}},
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        foreign_engine = create_async_engine(
            _DB_URL, connect_args={"server_settings": {"search_path": foreign_schema}},
        )
        foreign_factory = async_sessionmaker(foreign_engine, expire_on_commit=False)
        try:
            async with factory() as db:
                db.add(Project(id=project_id, slug="embed-history", display_name="History"))
                await db.flush()
                db.add(ProjectAgentConfig(project_id=project_id, enabled=True))
                db.add(UserAccessBinding(user_identity=subject, project_id=project_id, role="viewer"))
                human = AgentConversation(project_id=project_id, caller_kind="tenant_user", caller_ref=subject)
                owned = AgentConversation(project_id=project_id, caller_kind="embed_user", caller_ref=user.user_id)
                # Label-keyed rows require an explicit operator repair before
                # a decoded embed principal can access them.
                legacy = AgentConversation(project_id=project_id, caller_kind="embed_user", caller_ref=subject)
                unselected = AgentConversation(project_id=project_id, caller_kind="embed_user", caller_ref=subject)
                db.add_all([human, owned, legacy, unselected])
                await db.commit()
            async with foreign_factory() as db:
                db.add(Project(id=project_id, slug="other-history", display_name="Other history"))
                await db.flush()
                db.add(AgentConversation(id=legacy.id, project_id=project_id, caller_kind="embed_user", caller_ref=subject))
                await db.commit()

            async def tenant_db(_tenant_id):
                async with factory() as db:
                    yield db

            monkeypatch.setattr(conversations, "get_tenant_db", tenant_db)
            async def migration_db(tenant_id):
                selected_factory = {"embed-history": factory, "another-tenant": foreign_factory}[tenant_id]
                async with selected_factory() as db:
                    yield db

            monkeypatch.setattr(migration, "get_tenant_db", migration_db)
            human_user = CurrentUser(subject, "embed-history", subject, "viewer")

            async def assert_human_isolation():
                listed = await conversations.list_conversations(project_id, human_user)
                assert [c.id for c in listed] == [human.id]
                assert (await conversations.get_conversation(project_id, human.id, human_user)).id == human.id
                for row in (legacy, unselected):
                    with pytest.raises(HTTPException) as failure:
                        await conversations.get_conversation(project_id, row.id, human_user)
                    assert failure.value.status_code == 404
                    with pytest.raises(HTTPException) as failure:
                        await conversations.delete_conversation(project_id, row.id, human_user)
                    assert failure.value.status_code == 404

            await assert_human_isolation()
            listed = await conversations.list_conversations(project_id, renewed)
            assert [c.id for c in listed] == [owned.id]
            opened = await conversations.get_conversation(project_id, owned.id, renewed)
            assert opened.id == owned.id
            for row in (human, legacy):
                with pytest.raises(HTTPException) as failure:
                    await conversations.get_conversation(project_id, row.id, user)
                assert failure.value.status_code == 404
            other_tenant = _build_user_from_payload({
                "sub": subject, "tenant_id": "another-tenant", "aud": "embed",
                "project_ids": [str(project_id)], "capabilities": ["chat"],
            })
            with pytest.raises(HTTPException) as failure:
                await conversations.get_conversation(project_id, owned.id, other_tenant)
            assert failure.value.status_code == 404

            # A complete selection is validated before any ownership changes.
            with pytest.raises(ValueError, match="specified embed identity"):
                await migration.migrate_conversations("embed-history", subject, [legacy.id, human.id], apply=True)
            with pytest.raises(ValueError, match="does not exist"):
                await migration.migrate_conversations("embed-history", subject, [legacy.id, uuid4()], apply=True)
            assert await migration.migrate_conversations("embed-history", subject, [legacy.id]) == 1
            async with factory() as db:
                assert (await db.get(AgentConversation, legacy.id)).caller_ref == subject
            assert await migration.migrate_conversations("embed-history", subject, [legacy.id], apply=True) == 1
            assert await migration.migrate_conversations("embed-history", subject, [legacy.id], apply=True) == 0
            async with foreign_factory() as db:
                assert (await db.get(AgentConversation, legacy.id)).caller_ref == subject
            for token in (user, renewed):
                listed = await conversations.list_conversations(project_id, token)
                assert {c.id for c in listed} == {owned.id, legacy.id}
                assert (await conversations.get_conversation(project_id, legacy.id, token)).id == legacy.id
            await assert_human_isolation()
            with pytest.raises(HTTPException) as failure:
                await conversations.get_conversation(project_id, legacy.id, other_tenant)
            assert failure.value.status_code == 404
            async with factory() as db:
                for row in (human, unselected):
                    assert (await db.get(AgentConversation, row.id)).caller_ref == subject
                assert (await db.get(AgentConversation, unselected.id)).deleted_at is None
            await conversations.delete_conversation(project_id, legacy.id, renewed)
            assert [c.id for c in await conversations.list_conversations(project_id, renewed)] == [owned.id]
            async with factory() as db:
                assert (await db.get(AgentConversation, legacy.id)).deleted_at is not None
        finally:
            await engine.dispose()
            await foreign_engine.dispose()


async def test_project_gates_distinguish_model_and_project_grants(monkeypatch, tenant_schema_pool):
    from shared.db.models import Model
    from src.api import agent_config
    from src.auth.project_access import require_project_chat_access

    project_id = uuid4()
    caller = CurrentUser("member@example.test", "test", "member@example.test", role="member")
    async with tenant_schema_pool.schema(_DB_URL, tables=("user_access_bindings",)) as schema:
        engine = create_async_engine(_DB_URL, connect_args={"server_settings": {"search_path": schema}})
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async def tenant_db(_tenant_id):
            async with factory() as session:
                yield session

        monkeypatch.setattr(agent_config, "get_tenant_db", tenant_db)
        try:
            async with factory() as db:
                db.add(Project(id=project_id, slug="sales", display_name="Sales"))
                await db.flush()
                model = Model(project_id=project_id, slug="orders", display_name="Orders", seed=uuid4().hex)
                db.add(model)
                await db.flush()
                db.add(UserAccessBinding(user_identity=caller.user_id, project_id=project_id,
                                         model_id=model.id, role="modeler"))
                await db.commit()
                with pytest.raises(HTTPException) as denied:
                    await require_project_chat_access(db, caller, project_id=project_id)
                assert denied.value.status_code == 403
                project = UserAccessBinding(user_identity=caller.user_id, project_id=project_id, role="viewer")
                db.add(project)
                await db.commit()
                await require_project_chat_access(db, caller, project_id=project_id)
                with pytest.raises(HTTPException) as denied:
                    await agent_config._require_project_modeller(project_id, caller)
                assert denied.value.status_code == 403
                project.role = "modeler"
                await db.commit()
                await agent_config._require_project_modeller(project_id, caller)
        finally:
            await engine.dispose()
