"""Provider selection through persisted project assignments."""
import uuid

import pytest

from shared.db.models import AuditEvent, LLMProviderConfig, ProjectAgentConfig
from shared.llm.config_resolution import resolve_agent_llm_failover_configs
from tests.integration.test_orphaned_budget_reservation_db import _DB_URL, _isolated_schema, _seed_project

pytestmark = [pytest.mark.integration, pytest.mark.asyncio,
              pytest.mark.skipif(not _DB_URL, reason="scratch PostgreSQL required")]


async def test_removing_the_answer_assignment_does_not_select_a_backup(tenant_schema_pool):
    async with _isolated_schema(tenant_schema_pool) as factory:
        project = uuid.uuid4()
        await _seed_project(factory, project)
        async with factory() as db:
            primary = LLMProviderConfig(project_id=project, provider="gemini", display_name="primary",
                                        model_name="one", config={"use_operator": True})
            backup = LLMProviderConfig(project_id=project, provider="google", display_name="backup",
                                       model_name="two", config={"use_operator": True})
            other = LLMProviderConfig(project_id=project, provider="google", display_name="different payer",
                                      model_name="three")
            db.add_all([primary, backup, other])
            await db.flush()
            db.add(ProjectAgentConfig(project_id=project, answer_llm_config_id=primary.id))
            await db.commit()
            configs = await resolve_agent_llm_failover_configs(project, "answer", db)
            assert [cfg.config_id for cfg in configs] == [primary.id, backup.id]
            await db.delete(primary)
            await db.commit()
        async with factory() as db:
            for role in ("answer", "judge"):
                with pytest.raises(ValueError, match="No LLM configuration"):
                    await resolve_agent_llm_failover_configs(project, role, db)

async def test_rubric_changes_leave_an_audit_trail_without_rubric_content(tenant_schema_pool, monkeypatch):
    from sqlalchemy import select
    from shared.auth.middleware import CurrentUser
    from src.api import rubrics

    async with _isolated_schema(tenant_schema_pool) as factory:
        project = uuid.uuid4()
        await _seed_project(factory, project)

        async def sessions(_tenant):
            async with factory() as db:
                yield db

        monkeypatch.setattr(rubrics, "get_tenant_db", sessions)
        user = CurrentUser(user_id="admin", tenant_id="tenant", email="admin@example.test", role="tenant_admin")
        body = rubrics.RubricBody(name="Private criteria", sections=[{"text": "private content"}])
        saved = await rubrics.create_rubric(project, body, user)
        await rubrics.delete_rubric(project, saved.id, user)
        async with factory() as db:
            events = (await db.scalars(select(AuditEvent).where(AuditEvent.target_id == saved.id))).all()
            assert sorted(e.action for e in events) == ["agent_rubric.create", "agent_rubric.delete"]
            assert all(e.actor_email == user.email and "private" not in str(e.detail).lower() for e in events)
