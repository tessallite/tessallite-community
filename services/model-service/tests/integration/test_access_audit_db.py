"""Persisted project, group and personal access decisions."""
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from shared.audit.logger import AuditWriteError
from shared.auth.middleware import CurrentUser, get_current_user
from shared.db.models import (
    AuditEvent, IdpGroupRoleMapping, LocalUser, Model, TenantSetting, UserAccessBinding,
)
from src.api import audit, group_mappings, pat_tokens, projects, security_audit, sso, webhooks
from src.auth.model_access import ensure_model_access
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="requires PostgreSQL"),
]


@pytest.fixture
async def access_db(monkeypatch, tenant_schema_pool):
    tables = ("user_access_bindings", "audit_events", "personal_access_tokens",
              "idp_group_role_mappings", "tenant_settings", "query_logs", "webhook_endpoints")
    async with _isolated_schema(pool=tenant_schema_pool, tables=tables) as (factory, _):
        async def sessions(tenant_id):
            async with factory() as db:
                db.info["tenant_id"] = tenant_id
                yield db

        for module in (projects, group_mappings, pat_tokens, audit, webhooks, sso, security_audit):
            monkeypatch.setattr(module, "get_tenant_db", sessions)
        email = "admin@example.test"
        user = CurrentUser(email, "access-test", email, "tenant_admin", account_id=uuid4())
        async with factory() as db:
            db.add(LocalUser(id=user.account_id, username="admin", email=email,
                             hashed_password="unused", role=user.role))
            db.add(TenantSetting(key="audit.log_level", value_json="off"))
            db.add(TenantSetting(key="xmla.windows_auth.ntlm_token_fallback", value_json=False))
            await db.commit()
        yield factory, user


async def test_access_history_survives_disabled_optional_logging(access_db):
    factory, user = access_db
    project = await projects.create_project(projects.ProjectCreate(slug="sales"), user)
    for active in (False, True):
        await projects.update_project(project.id, projects.ProjectUpdate(is_active=active), user)
    mapping = await group_mappings.create_group_mapping(
        group_mappings.GroupMappingCreate(idp_group_name="staff", role="viewer"), user,
    )
    await group_mappings.update_group_mapping(
        mapping.id, group_mappings.GroupMappingUpdate(role="admin"), user,
    )
    await group_mappings.delete_group_mapping(mapping.id, user)
    token = await pat_tokens.create_token(pat_tokens.PersonalAccessTokenCreate(), user)
    await pat_tokens.revoke_token(str(token.pat.id), user)
    await pat_tokens.revoke_token(str(token.pat.id), user)

    async with factory() as db:
        rows = (await db.scalars(select(AuditEvent).order_by(AuditEvent.timestamp))).all()
        assert [(row.action, row.target_id) for row in rows] == [
            ("project.create", project.id), ("project.update", project.id),
            ("project.update", project.id), ("group_mapping.create", mapping.id),
            ("group_mapping.update", mapping.id), ("group_mapping.delete", mapping.id),
            ("pat.create", token.pat.id), ("pat.revoke", token.pat.id),
        ]
        assert all(row.actor_email == user.email for row in rows)
        assert [row.detail["is_active"] for row in rows[:3]] == [True, False, True]
        assert rows[4].detail == {"old_role": "viewer", "new_role": "admin"}
        assert rows[6].detail == {"expires_at": token.pat.expires_at.isoformat()}
        assert rows[7].detail is None


async def test_rejected_audit_cannot_leave_an_admin_mapping(access_db):
    factory, user = access_db
    async with factory() as db:
        await db.execute(text("ALTER TABLE audit_events ADD CONSTRAINT reject_event CHECK (false)"))
        await db.commit()
    try:
        with pytest.raises(AuditWriteError):
            await group_mappings.create_group_mapping(
                group_mappings.GroupMappingCreate(idp_group_name="staff", role="admin"), user,
            )
        async with factory() as db:
            assert await db.scalar(select(IdpGroupRoleMapping)) is None
    finally:
        async with factory() as db:
            await db.execute(text("ALTER TABLE audit_events DROP CONSTRAINT reject_event"))
            await db.commit()


async def test_metadata_access_is_limited_to_the_bound_model(access_db):
    factory, admin = access_db
    project = await projects.create_project(projects.ProjectCreate(slug="orders"), admin)
    user = CurrentUser("reader@example.test", admin.tenant_id, "reader@example.test", "member")
    async with factory() as db:
        first, second = [
            Model(project_id=project.id, slug=name, display_name=name, seed=uuid4().hex)
            for name in ("north", "south")
        ]
        db.add_all([first, second])
        await db.flush()
        db.add(UserAccessBinding(user_identity=user.user_id, project_id=project.id,
                                 model_id=first.id, role="viewer"))
        await db.commit()
        assert await ensure_model_access(project.id, first.id, user, db) is first
        with pytest.raises(HTTPException) as denied:
            await ensure_model_access(project.id, second.id, user, db)
        assert denied.value.status_code == 403


async def test_tenant_management_requires_more_than_project_admin(access_db):
    _, admin = access_db
    await projects.create_project(projects.ProjectCreate(slug="sales"), admin)
    member = CurrentUser(admin.user_id, admin.tenant_id, admin.email, "member", account_id=admin.account_id)
    app = FastAPI()
    for module in (audit, webhooks, security_audit, sso, group_mappings):
        app.include_router(module.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for caller, status in ((member, 403), (admin, 200)):
            app.dependency_overrides[get_current_user] = lambda: caller
            for path in ("/admin/audit-events", "/admin/webhooks", "/admin/security-audit",
                         "/auth/sso-config", "/admin/group-mappings"):
                response = await client.get(path)
                assert response.status_code == status, path
