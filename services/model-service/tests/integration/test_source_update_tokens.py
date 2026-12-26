"""Tenant scope, revocation and the durable audit trail at the HTTP boundary."""
from __future__ import annotations

import os
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db.models import AuditEvent, Project, ProjectConnection, SourceUpdateToken, TenantSetting
from src.api import source_updates

DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
pytestmark = [pytest.mark.integration, pytest.mark.skipif(not DB_URL, reason="no versioning DB URL configured")]


@pytest.mark.asyncio
async def test_event_token_audit_and_revocation_with_tenant_isolation(client, override_auth, monkeypatch, tenant_schema_pool):
    override_auth.role = "member"
    assert (await client.get("/api/v1/source-update-tokens")).status_code == 403
    override_auth.role = "tenant_admin"
    async with (
        tenant_schema_pool.schema(DB_URL) as own_schema,
        tenant_schema_pool.schema(DB_URL) as other_schema,
    ):
        engines = {
            slug: create_async_engine(DB_URL, connect_args={"server_settings": {"search_path": f'"{schema}"'}})
            for slug, schema in ((override_auth.tenant_id, own_schema), ("other", other_schema))
        }
        try:
            sessions = {
                slug: async_sessionmaker(engine, expire_on_commit=False)
                for slug, engine in engines.items()
            }
            await verify_source_update_token(client, monkeypatch, sessions, override_auth.tenant_id)
        finally:
            for engine in engines.values():
                await engine.dispose()


async def verify_source_update_token(client, monkeypatch, sessions, tenant_slug):
    async def tenant_db(slug):
        async with sessions[slug]() as db:
            yield db

    async def active_tenant(slug):
        if slug not in sessions:
            raise source_updates.TenantDisabledError()

    monkeypatch.setattr(source_updates, "get_tenant_db", tenant_db)
    monkeypatch.setattr(source_updates, "require_active_tenant", active_tenant)

    async with sessions[tenant_slug]() as db:
        project = Project(slug="sales", display_name="Sales")
        connection = ProjectConnection(
            project=project, display_name="Source", connection_type="postgresql", encrypted_credentials=b"unused",
        )
        db.add_all([connection, TenantSetting(key="audit.log_level", value_json="off")])
        await db.flush()
        connection_id = str(connection.id)
        await db.commit()

    management = "/api/v1/source-update-tokens"
    response = await client.post(management, json={"label": "Orders load"})
    assert response.status_code == 201
    issued = response.json()
    assert issued["token"] not in (await client.get(management)).text
    endpoint = f"/api/v1/source-updates/{tenant_slug}"
    payload = {"connection_id": connection_id, "tables": ["public.orders"]}
    assert (await client.post(endpoint, json=payload)).status_code == 401

    headers = {"Authorization": "Bearer " + issued["token"]}
    response = await client.post(endpoint, json=payload, headers=headers)
    assert response.status_code == 202
    assert response.json() == {"models": 0, "aggregates": 0, "pockets": 0, "named_queries": 0}
    assert (await client.post(endpoint, json={**payload, "connection_id": str(uuid4())}, headers=headers)).status_code == 404
    assert (await client.post(endpoint, json={**payload, "tables": []}, headers=headers)).status_code == 422
    assert (await client.post("/api/v1/source-updates/other", json=payload, headers=headers)).status_code == 401
    assert (await client.post("/api/v1/source-updates/unknown", json=payload, headers=headers)).status_code == 401
    assert (await client.delete(f"{management}/{issued['id']}")).status_code == 204
    assert (await client.post(endpoint, json=payload, headers=headers)).status_code == 401

    # Make a request without the admin-auth fixture to prove the bearer is
    # rejected by the standard authentication boundary.
    from src.auth.middleware import get_current_user
    from tests.conftest import app

    monkeypatch.delitem(app.dependency_overrides, get_current_user)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as anonymous:
        assert (await anonymous.get(management, headers=headers)).status_code == 401

    async with sessions[tenant_slug]() as db:
        stored = await db.scalar(select(SourceUpdateToken))
        assert stored.token_hash != issued["token"] and stored.revoked_at is not None
        audit_rows = list((await db.scalars(
            select(AuditEvent).where(AuditEvent.target_id == stored.id).order_by(AuditEvent.timestamp)
        )).all())
    assert [record.action.rsplit(".", 1)[-1] for record in audit_rows] == [
        "issue", "use", "use", "use", "revoke", "use",
    ]
    assert [record.detail["status"] for record in audit_rows if record.action.endswith(".use")] == [
        202, 404, 422, 401,
    ]
    assert issued["token"] not in str([record.detail for record in audit_rows])
