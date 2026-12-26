"""Exercise hosted-demo binding reconciliation through model-service and PostgreSQL."""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Header
from httpx import ASGITransport, AsyncClient

from shared.db.models import Model, Project, UserAccessBinding
from src.api import access, models, projects
from src.auth import rbac
from src.auth.middleware import CurrentUser, get_current_user

from .test_versioning_consistency_db import _DB_URL, _isolated_schema, _seed_model

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="TESSALLITE_VERSIONING_DB_URL required"),
]


@pytest.mark.parametrize("model_role", ["modeler", "admin"])
async def test_provisioned_demo_viewer_cannot_update_or_delete_models(
    model_role, monkeypatch, tenant_schema_pool
):
    demo_dir = Path(__file__).resolve().parents[5] / "deploy" / "hosted-demo"
    monkeypatch.syspath_prepend(str(demo_dir))
    from principal import provision_demo_viewer

    monkeypatch.setenv("DEMO_VIEWER_EMAIL", "viewer@example.test")
    plan = provision_demo_viewer.resolve_plan()
    email, tenant = plan["email"], plan["tenant_slug"]
    admin = CurrentUser("owner@example.test", tenant, "owner@example.test", "tenant_admin")
    viewer = CurrentUser(email, tenant, email, "member")
    admin_headers = {"Authorization": "Bearer admin-token"}
    viewer_headers = {"Authorization": "Bearer viewer-token"}
    users = {admin_headers["Authorization"]: admin, viewer_headers["Authorization"]: viewer}

    tables = ("local_users", "user_access_bindings", "audit_events", "tenant_settings")
    async with _isolated_schema(pool=tenant_schema_pool, tables=tables) as (factory, _):
        async with factory() as db:
            model_id = await _seed_model(db)
            project_id = (await db.get(Model, model_id)).project_id
            project = await db.get(Project, project_id)
            project.slug = plan["project_slug"]
            db.add_all([
                UserAccessBinding(project_id=project_id, user_identity=email, role="modeler"),
                UserAccessBinding(
                    project_id=project_id, model_id=model_id,
                    user_identity=email.upper(), role=model_role,
                ),
            ])
            await db.commit()

        async def tenant_db(tenant_id):
            assert tenant_id == tenant
            async with factory() as db:
                db.info["tenant_id"] = tenant_id
                yield db

        async def authenticate(authorization: str = Header()):
            return users[authorization]

        app = FastAPI()
        for module in (access, models, projects):
            app.include_router(module.router, prefix="/api/v1")
        for module in (access, models, projects, rbac):
            monkeypatch.setattr(module, "get_tenant_db", tenant_db)
        monkeypatch.setattr(access, "emit_webhook", AsyncMock())
        app.dependency_overrides[get_current_user] = authenticate

        monkeypatch.setenv("ADMIN_TOKEN", "admin-token")
        monkeypatch.setenv("ADMIN_TENANT", tenant)
        monkeypatch.setenv("DEMO_VIEWER_PASSWORD", "test-only-password")
        monkeypatch.setenv("TPCDS_API_BASE", "http://model-service.test")
        loop = asyncio.get_running_loop()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://model-service.test") as client:
            def request(method, _base, path, token=None, body=None):
                # Stub credential handling. Access, project discovery and model writes use real routes.
                if method == "GET" and path == f"/api/v1/auth/users?tenant_id={tenant}":
                    return 200, [{"id": "viewer", "email": email, "role": "member"}]
                if method == "POST" and path == f"/api/v1/auth/users/viewer/reset-password?tenant_id={tenant}":
                    return 200, None
                if method == "POST" and path == "/api/v1/auth/login":
                    return 200, {"access_token": "viewer-token", "tenant_id": tenant}
                response = asyncio.run_coroutine_threadsafe(
                    client.request(method, path, headers={"Authorization": f"Bearer {token}"}, json=body),
                    loop,
                ).result()
                return response.status_code, response.json() if response.content else None

            monkeypatch.setattr(provision_demo_viewer, "_req", request)
            await asyncio.to_thread(provision_demo_viewer.execute, plan)

            project_path = f"/api/v1/projects/{project_id}"
            bindings = await client.get(f"{project_path}/access", headers=admin_headers)
            assert bindings.status_code == 200, bindings.text
            assert [(row["model_id"], row["role"]) for row in bindings.json()] == [(None, "viewer")]

            model_path = f"{project_path}/models/{model_id}"
            update = await client.patch(model_path, headers=viewer_headers, json={"display_name": "Changed"})
            delete = await client.delete(model_path, headers=viewer_headers)
            assert update.status_code == 403, update.text
            assert delete.status_code == 403, delete.text
