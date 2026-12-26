"""Embed grants at the HTTP boundary with persisted projects and bindings."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from shared.auth.middleware import CurrentUser, _build_user_from_payload, get_current_user
from shared.db.models import EmbedTokenMint, KPI, KPISnapshot, Model, ModelVersion, RevokedEmbedToken, UserAccessBinding
from shared.db import session as sessions
from shared.model_snapshot.serialiser import snapshot_model
from shared.tests.real_pg import registered_tenant_authority
from src.api import dimensions, embed, kpis, measures, models, named_sets, projects
from src.auth import rbac
from src.auth.local_backend import create_embed_token, decode_access_token
from src.auth.model_access import ensure_model_access
from tests.integration.test_versioning_consistency_db import (
    _DB_URL, _isolated_schema, _seed_model,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="requires an explicit disposable database"),
]


@pytest.fixture
async def embed_api(monkeypatch, tenant_schema_pool):
    async with (
        registered_tenant_authority(_DB_URL, monkeypatch, tenant_id="embed-access"),
        _isolated_schema(pool=tenant_schema_pool) as (factory, _),
    ):
        async with factory() as db:
            model_id = await _seed_model(db)
            from shared.db.models import Model
            project_id = (await db.get(Model, model_id)).project_id
            db.add(UserAccessBinding(
                user_identity="viewer@example.test", role="admin",
                project_id=project_id, source="manual",
            ))
            await db.commit()

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        for module in (projects, models, measures, dimensions, kpis, named_sets, rbac):
            monkeypatch.setattr(module, "get_tenant_db", tenant_db)
        # Exercise both the live tenant admission and the revocation lookup.
        async with sessions.SystemSessionLocal() as db:
            await db.run_sync(lambda s: RevokedEmbedToken.__table__.create(s.connection(), checkfirst=True))
            await db.commit()
        app = FastAPI()
        for module in (projects, models, measures, dimensions, kpis, named_sets):
            app.include_router(module.router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            yield client, factory, project_id, model_id


def _token(project_id, model_id, capabilities):
    return create_embed_token(
        user_identity="viewer@example.test", tenant_id="embed-access",
        project_ids=[str(project_id)], model_ids=[str(model_id)],
        capabilities=capabilities,
    )[0]


@pytest.mark.parametrize("capabilities", [None, [], ["chat"], ["query"]])
async def test_metadata_requires_explore_grant(embed_api, capabilities):
    client, _, project_id, model_id = embed_api
    headers = {"Authorization": "Bearer " + _token(project_id, model_id, capabilities)}
    base = f"/projects/{project_id}/models/{model_id}"
    for path in (
        "/projects", f"/projects/{project_id}", f"/projects/{project_id}/models",
        base, base + "/measures", base + "/dimensions",
    ):
        response = await client.get(path, headers=headers)
        assert response.status_code == 403, (path, response.text)
        assert "explore" in response.json()["detail"]


async def test_explore_grant_lists_only_the_scoped_project_and_model(embed_api):
    client, factory, project_id, model_id = embed_api
    async with factory() as db:
        await _seed_model(db)
        await db.commit()
    headers = {"Authorization": "Bearer " + _token(project_id, model_id, ["explore"])}
    response = await client.get("/projects", headers=headers)
    assert response.status_code == 200, response.text
    assert [p["id"] for p in response.json()] == [str(project_id)]
    response = await client.get(f"/projects/{project_id}/models", headers=headers)
    assert response.status_code == 200, response.text
    assert [m["id"] for m in response.json()] == [str(model_id)]
    response = await client.get(f"/projects/{uuid4()}", headers=headers)
    assert response.status_code == 403, response.text
    response = await client.get(f"/projects/{project_id}/models/{uuid4()}", headers=headers)
    assert response.status_code == 403, response.text


async def test_chat_grant_discovers_only_its_projects_without_explore(embed_api):
    """A chat token lists its permitted projects for chat but cannot explore.

    Covers Bug-19322, Bug-19323 and Bug-19400: the token names one project in
    capitals and one without hyphens, and both are listed in canonical form.
    """
    client, factory, project_id, _ = embed_api
    async with factory() as db:
        second = (await db.get(Model, await _seed_model(db))).project_id
        await _seed_model(db)
        await db.commit()

    def chat_token(capabilities):
        return create_embed_token(
            user_identity="viewer@example.test", tenant_id="embed-access",
            project_ids=[str(project_id).upper(), second.hex], capabilities=capabilities,
        )[0]

    token = chat_token(["chat", "query"])
    headers = {"Authorization": "Bearer " + token}
    response = await client.get("/projects/chat", headers=headers)
    assert response.status_code == 200, response.text
    assert sorted(p["id"] for p in response.json()) == sorted([str(project_id), str(second)])
    assert set(response.json()[0]) == {"id", "slug", "display_name"}
    assert (await client.get("/projects", headers=headers)).status_code == 403

    refused = await client.get(
        "/projects/chat", headers={"Authorization": "Bearer " + chat_token(["query", "explore"])},
    )
    assert refused.status_code == 403 and "chat" in refused.json()["detail"]

    async with sessions.SystemSessionLocal() as db:
        db.add(RevokedEmbedToken(
            jti=UUID(decode_access_token(token)["jti"]), tenant_id="embed-access",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        ))
        await db.commit()
    assert (await client.get("/projects/chat", headers=headers)).status_code == 401


async def test_kpi_execution_requires_query_grant_without_requiring_explore(embed_api):
    client, _, project_id, model_id = embed_api
    path = f"/projects/{project_id}/models/{model_id}/kpis/{uuid4()}/evaluate"
    for capabilities in ([], ["chat"], ["explore"]):
        headers = {"Authorization": "Bearer " + _token(project_id, model_id, capabilities)}
        response = await client.post(path, headers=headers, json={})
        assert response.status_code == 403, response.text
        assert "query" in response.json()["detail"]
    headers = {"Authorization": "Bearer " + _token(project_id, model_id, ["query"])}
    response = await client.post(path, headers=headers, json={})
    assert response.status_code == 404, response.text


@pytest.mark.parametrize("suffix", ["snapshots", "trend-series", "snapshots/latest"])
async def test_kpi_history_requires_query_grant(embed_api, monkeypatch, suffix):
    client, factory, project_id, model_id = embed_api
    async with factory() as db:
        kpi = KPI(model_id=model_id, name="Value", expression="literal(42)",
                  kpi_type="simple_measure", is_deployed=True)
        db.add(kpi)
        await db.flush()
        db.add(KPISnapshot(kpi_id=kpi.id, value=42))
        version = ModelVersion(model_id=model_id, version_number=1,
            snapshot_json=await snapshot_model(model_id, db), created_by="fixture")
        db.add(version)
        await db.flush()
        model = await db.get(Model, model_id)
        model.deployed_version_id = version.id
        await db.commit()

    # The external query-router bind probe is outside this capability boundary.
    async def binds(*args, **kwargs):
        return True

    monkeypatch.setattr(kpis, "_kpi_binds_for_persona", binds)
    path = f"/projects/{project_id}/models/{model_id}/kpis/{kpi.id}/{suffix}"
    for capabilities in ([], ["chat"], ["explore"]):
        headers = {"Authorization": "Bearer " + _token(project_id, model_id, capabilities)}
        response = await client.get(path, headers=headers)
        assert response.status_code == 403, response.text
        assert "query" in response.json()["detail"]
    headers = {"Authorization": "Bearer " + _token(project_id, model_id, ["query"])}
    response = await client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    rows = response.json()
    assert (rows[0] if isinstance(rows, list) else rows)["value"] == 42
    headers = {"Authorization": "Bearer " + _token(project_id, uuid4(), ["query"])}
    response = await client.get(path, headers=headers)
    assert response.status_code == 403, response.text


# A fixed absent set id: parallel workers must collect identical test ids.
_ABSENT_SET_ID = "00000000-0000-4000-8000-0000000000a5"


@pytest.mark.parametrize("suffix, expected", [(f"/{_ABSENT_SET_ID}/preview", 404), ("/preview-by-definition", 200)])
async def test_named_set_preview_requires_query_grant(embed_api, suffix, expected):
    client, _, project_id, model_id = embed_api
    path = f"/projects/{project_id}/models/{model_id}/named-sets{suffix}"
    for capabilities in ([], ["chat"], ["explore"]):
        headers = {"Authorization": "Bearer " + _token(project_id, model_id, capabilities)}
        response = await client.post(path, headers=headers, json={})
        assert response.status_code == 403, response.text
        assert "query" in response.json()["detail"]
    headers = {"Authorization": "Bearer " + _token(project_id, model_id, ["query"])}
    response = await client.post(path, headers=headers, json={})
    assert response.status_code == expected, response.text


async def test_embed_label_cannot_use_a_human_model_access_binding(embed_api):
    _, factory, project_id, model_id = embed_api
    user = _build_user_from_payload(decode_access_token(
        _token(project_id, model_id, ["explore"]),
    ))
    async with factory() as db:
        with pytest.raises(HTTPException) as failure:
            await ensure_model_access(project_id, model_id, user, db)
    assert failure.value.status_code == 403


async def test_embed_inventory_requires_an_authorized_tenant(embed_api, monkeypatch):
    _, factory, project_id, model_id = embed_api
    async with factory() as db:
        db.add(EmbedTokenMint(
            jti=uuid4(), actor_email="issuer@example.test", user_identity="Customer",
            project_ids=[str(project_id)], model_ids=[str(model_id)], capabilities=["query"],
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        ))
        await db.commit()

    async def tenant_db(slug):
        assert slug == "embed-access"
        async with factory() as db:
            yield db

    monkeypatch.setattr(embed, "get_tenant_db", tenant_db)
    monkeypatch.setattr(embed, "get_tenant_maintenance_db", tenant_db)
    app = FastAPI()
    app.include_router(embed.router)
    caller = CurrentUser("root", "__system__", "root@example.test", role="system_admin")
    app.dependency_overrides[get_current_user] = lambda: caller
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        path = "/auth/embed-tokens"
        assert (await client.get(path)).status_code == 422
        result = await client.get(path, params={"tenant_id": "embed-access"})
        assert result.status_code == 200
        row, = result.json()
        assert row["project_names"] == ["P"] and row["model_names"] == ["M"]
        assert row["actor_email"] == "issuer@example.test" and row["capabilities"] == ["query"]
        caller = CurrentUser("admin", "embed-access", "admin@example.test", role="tenant_admin")
        assert (await client.get(path)).json() == [row]
        assert (await client.get(path, params={"tenant_id": "other"})).status_code == 403
        caller = CurrentUser("member", "embed-access", "member@example.test", role="member")
        assert (await client.get(path)).status_code == 403
