import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from shared.db.models import AuditEvent
from src.api import auth
from src.auth.middleware import CurrentUser, get_current_user

from .test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="TESSALLITE_VERSIONING_DB_URL required"),
]

_TENANT_ID = "bootstrap-test"
_BOOTSTRAP_PATH = f"/api/v1/auth/users/bootstrap?tenant_id={_TENANT_ID}"
_USERS_PATH = f"/api/v1/auth/users?tenant_id={_TENANT_ID}"
_ACCOUNT = {
    "username": "first-admin",
    "email": "first-admin@example.test",
    "password": "FirstAdminFixture123",
}


@pytest.fixture
async def bootstrap_client(monkeypatch, tenant_schema_pool):
    tables = ("audit_events", "local_users", "tenant_settings")
    async with _isolated_schema(pool=tenant_schema_pool, tables=tables) as (factory, _):
        async def tenant_db(tenant_id):
            assert tenant_id == _TENANT_ID
            async with factory() as db:
                yield db

        monkeypatch.setattr(auth, "get_tenant_db", tenant_db)
        monkeypatch.setattr(auth, "get_tenant_maintenance_db", tenant_db)
        app = FastAPI()
        app.include_router(auth.router, prefix="/api/v1")
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            "operator@example.test", "__system__", "operator@example.test", "system_admin",
        )
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://model-service.test") as client:
            yield client, factory


@pytest.mark.parametrize("role_fields", [{}, {"role": "tenant_admin"}], ids=["omitted-role", "explicit-admin"])
async def test_bootstrap_persists_the_first_tenant_administrator(bootstrap_client, role_fields):
    """Bootstrap commits the administrator and user creation audit (Bug-15596)."""
    client, factory = bootstrap_client
    response = await client.post(_BOOTSTRAP_PATH, json={**_ACCOUNT, **role_fields})
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["role"] == "tenant_admin"
    assert created["is_active"] is True

    retry = await client.post(_BOOTSTRAP_PATH, json=_ACCOUNT)
    assert retry.status_code == 403, retry.text

    users = await client.get(_USERS_PATH)
    assert users.status_code == 200, users.text
    user, = users.json()
    assert (user["id"], user["role"], user["is_active"]) == (created["id"], "tenant_admin", True)
    async with factory() as db:
        event = (await db.scalars(select(AuditEvent).where(AuditEvent.action == "user.create"))).one()
        assert event.actor_email == "operator@example.test"
        assert (event.target_type, str(event.target_id), event.target_name) == ("user", user["id"], _ACCOUNT["email"])
        assert event.detail == {"role": "tenant_admin"}


async def test_bootstrap_refuses_a_member_and_leaves_the_tenant_empty(bootstrap_client):
    client, _ = bootstrap_client
    response = await client.post(_BOOTSTRAP_PATH, json={**_ACCOUNT, "role": "member"})
    assert response.status_code == 422, response.text

    users = await client.get(_USERS_PATH)
    assert users.status_code == 200, users.text
    assert users.json() == []


async def test_bootstrap_rolls_back_when_the_required_audit_cannot_be_written(bootstrap_client):
    """A failed audit insert leaves the workspace empty (Bug-15596)."""
    client, factory = bootstrap_client
    async with factory.begin() as db:
        await db.execute(text(
            "ALTER TABLE audit_events ADD CONSTRAINT refuse_creation CHECK (action <> 'user.create')"
        ))
    try:
        response = await client.post(_BOOTSTRAP_PATH, json=_ACCOUNT)
        assert response.status_code == 500, response.text
        users = await client.get(_USERS_PATH)
        assert users.status_code == 200, users.text
        assert users.json() == []
    finally:
        async with factory.begin() as db:
            await db.execute(text("ALTER TABLE audit_events DROP CONSTRAINT refuse_creation"))


async def test_account_validation_preserves_existing_users(bootstrap_client):
    from shared.db.models import LocalUser

    client, factory = bootstrap_client
    for path in (_BOOTSTRAP_PATH, _USERS_PATH):
        response = await client.post(path, json={**_ACCOUNT, "email": "  "})
        assert response.status_code == 422, response.text
    assert (await client.get(_USERS_PATH)).json() == []

    async with factory.begin() as db:
        alice = LocalUser(username="alice", email="alice@example.com", hashed_password="x")
        bob = LocalUser(username="bob", email="bob@example.com", hashed_password="x")
        db.add_all([alice, bob])
    response = await client.patch(
        f"/api/v1/auth/users/{alice.id}?tenant_id={_TENANT_ID}", json={"email": "  "},
    )
    assert response.status_code == 422, response.text
    response = await client.post(_USERS_PATH, json={**_ACCOUNT, "username": alice.username, "email": bob.email})
    assert response.status_code == 409, response.text
    users = (await client.get(_USERS_PATH)).json()
    assert [(u["username"], u["email"]) for u in users] == [
        ("alice", "alice@example.com"), ("bob", "bob@example.com"),
    ]
