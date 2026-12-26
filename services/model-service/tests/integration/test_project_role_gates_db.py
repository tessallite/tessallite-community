"""Exercise project and tenant role gates through HTTP with persisted bindings."""
from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request

from shared.auth.service_principal import SCOPE_KPI_EVALUATE
from shared.db.models import Model, UserAccessBinding
from shared.db.session import get_system_db
from src.api import access, connections, git_settings, kpis, models, project_settings, projects
from src.auth import rbac
from src.auth.middleware import CurrentEmbedUser, CurrentServiceUser, CurrentUser, get_current_user
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema, _seed_model

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="requires an explicit disposable database"),
]


@pytest.fixture
async def role_api(monkeypatch, tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async with factory() as db:
            model_id = await _seed_model(db)
            project_id = (await db.get(Model, model_id)).project_id
            db.add_all([
                UserAccessBinding(
                    user_identity="model-admin@example.test", project_id=project_id,
                    model_id=model_id, role="admin", source="manual",
                ),
                UserAccessBinding(
                    user_identity="project-admin@example.test", project_id=project_id,
                    role="admin", source="manual",
                ),
                # A second, valid binding in the same project for the same caller.
                UserAccessBinding(
                    user_identity="project-admin@example.test", project_id=project_id,
                    model_id=model_id, role="viewer", source="manual",
                ),
                # A project viewer whose stronger model binding is not project authority.
                UserAccessBinding(
                    user_identity="project-viewer@example.test", project_id=project_id,
                    role="viewer", source="manual",
                ),
                UserAccessBinding(
                    user_identity="project-viewer@example.test", project_id=project_id,
                    model_id=model_id, role="admin", source="manual",
                ),
            ])
            await db.commit()

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        embed = dict(user_id="embed:reader", tenant_id="role-gates", email="reader@example.test",
                     project_ids=[str(project_id)], model_ids=[str(model_id)])
        service = dict(principal="scheduler", tenant_id="role-gates", role="kpi_evaluator")
        kpi_callers = {
            "embed-query": CurrentEmbedUser(**embed, capabilities=["query"]),
            "embed-explore": CurrentEmbedUser(**embed, capabilities=["explore"]),
            "service-kpi": CurrentServiceUser(**service, scopes=[SCOPE_KPI_EVALUATE]),
            "service-other": CurrentServiceUser(**service, scopes=["other.scope"]),
        }

        async def authenticate(request: Request):
            identity = request.headers["X-Test-Identity"]
            if identity in kpi_callers:
                return kpi_callers[identity]
            email = f"{identity}@example.test"
            return CurrentUser(
                user_id=email, email=email, tenant_id="role-gates",
                role="tenant_admin" if identity == "tenant-admin" else "member",
            )

        app = FastAPI()
        app.dependency_overrides[get_current_user] = authenticate
        for module in (access, connections, git_settings, kpis, models, project_settings, projects):
            monkeypatch.setattr(module, "get_tenant_db", tenant_db)
            app.include_router(module.router)
        # Project settings fall back to tenant values and registry defaults here.
        app.dependency_overrides[get_system_db] = lambda: None
        monkeypatch.setattr(project_settings, "emit_webhook", AsyncMock())
        monkeypatch.setattr(rbac, "get_tenant_db", tenant_db)
        app.include_router(git_settings.project_router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            yield client, project_id, model_id


async def test_model_binding_cannot_authorize_project_resources(role_api):
    """Project resources follow the project-wide binding. A model binding alone
    is refused, and a caller who holds both is admitted without error
    (Bug-15573, Bug-15382)."""
    client, project_id, model_id = role_api
    project = f"/projects/{project_id}"
    model_admin = {"X-Test-Identity": "model-admin"}
    project_admin = {"X-Test-Identity": "project-admin"}

    model = await client.get(f"{project}/models/{model_id}", headers=model_admin)
    assert model.status_code == 200, model.text
    assert model.json()["caller_can_admin"] is True

    for suffix in ("", "/access", "/connections", "/git-settings", "/settings"):
        path = project + suffix
        scoped = await client.get(path, headers=model_admin, params={"model_id": str(model_id)})
        assert scoped.status_code == 403, (path, scoped.text)
        project_wide = await client.get(path, headers=project_admin, params={"model_id": "ignored"})
        assert project_wide.status_code == 200, (path, project_wide.text)


async def test_project_settings_and_git_writes_follow_the_project_wide_role(role_api, monkeypatch):
    """A caller with several bindings in the project saves and reads project
    settings and the project's Git remote; a model binding, even admin, gives
    no project write authority (Bug-15573, Bug-15382)."""
    client, project_id, model_id = role_api
    project = f"/projects/{project_id}"
    project_admin = {"X-Test-Identity": "project-admin"}
    key = "metadata.authority.description"
    remote = {"remote_url": "https://git.example.test/models.git", "branch": "models"}
    git = project + "/git-settings"
    checked = []
    monkeypatch.setattr(git_settings, "check_remote", checked.append)
    writes = (
        ("PUT", f"{project}/settings/{key}", {"json": {"value": "collibra"}}),
        ("PUT", git, {"json": remote}),
        ("POST", git + "/test", {}),
        ("DELETE", git, {}),
    )

    for identity in ("model-admin", "project-viewer"):
        for method, path, body in (("GET", git, {}), *writes):
            denied = await client.request(
                method, path, headers={"X-Test-Identity": identity},
                params={"model_id": str(model_id)}, **body,
            )
            assert denied.status_code == 403, (identity, method, path, denied.text)
    viewer_read = await client.get(project + "/settings", headers={"X-Test-Identity": "project-viewer"})
    assert viewer_read.status_code == 200, viewer_read.text

    saved = await client.put(f"{project}/settings/{key}", headers=project_admin, json={"value": "collibra"})
    assert saved.status_code == 200, saved.text
    listed = await client.get(project + "/settings", headers=project_admin)
    assert listed.status_code == 200, listed.text
    item = next(item for item in listed.json()["items"] if item["key"] == key)
    assert (item["own_value"], item["effective_value"]) == ("collibra", "collibra")

    saved = await client.put(git, headers=project_admin, json=remote)
    assert saved.status_code == 200, saved.text
    read = await client.get(git, headers=project_admin)
    assert read.status_code == 200, read.text
    assert {k: read.json()[k] for k in remote} == remote
    tested = await client.post(git + "/test", headers=project_admin)
    assert tested.json() == {"success": True, "message": "OK"}
    assert [r.url for r in checked] == [remote["remote_url"]]
    removed = await client.delete(git, headers=project_admin)
    assert removed.status_code == 204, removed.text
    unconfigured = await client.post(git + "/test", headers=project_admin)
    assert unconfigured.status_code == 400, unconfigured.text


async def test_tenant_default_git_settings_require_tenant_admin(role_api):
    client, project_id, _ = role_api
    path = "/tenants/me/git-settings"
    project_admin = {"X-Test-Identity": "project-admin"}
    tenant_admin = {"X-Test-Identity": "tenant-admin"}
    settings = {"remote_url": "https://git.example.test/models.git", "branch": "models"}

    for method, route, body in (
        ("GET", path, {}),
        ("PUT", path, {"json": settings}),
        ("POST", path + "/test", {}),
    ):
        denied = await client.request(
            method, route, headers=project_admin, params={"project_id": str(project_id)}, **body,
        )
        assert denied.status_code == 403, (method, denied.text)

    unconfigured = await client.post(path + "/test", headers=tenant_admin)
    assert unconfigured.status_code == 400, unconfigured.text
    assert unconfigured.json()["detail"] == "No remote URL configured."
    saved = await client.put(path, headers=tenant_admin, json=settings)
    assert saved.status_code == 200, saved.text
    read = await client.get(path, headers=tenant_admin)
    assert read.status_code == 200, read.text
    assert {key: read.json()[key] for key in settings} == settings


async def test_kpi_batch_requires_model_access_and_evaluation_grant(role_api):
    client, project_id, model_id = role_api
    path = f"/projects/{project_id}/models/{model_id}/kpis/evaluate-batch"
    missing_kpi = str(uuid4())

    for identity, status in (
        ("model-admin", 200),
        ("embed-query", 200),
        ("service-kpi", 200),
        ("no-binding", 403),
        ("embed-explore", 403),
        ("service-other", 403),
    ):
        response = await client.post(
            path, headers={"X-Test-Identity": identity}, json={"kpi_ids": [missing_kpi]},
        )
        assert response.status_code == status, (identity, response.text)
        if status == 200:
            results = response.json()["results"]
            assert [(row["kpi_id"], row["value"]) for row in results] == [(missing_kpi, None)]
