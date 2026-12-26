"""Behaviour guards for tenant provisioning bounds, lockout release and client address.

Covers Bug-14254, Bug-14260, Bug-14895, Bug-14255 and Bug-14957.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from shared.auth.backend import AuthChain
from shared.db.models import SystemTenant
from shared.schemas.pydantic_models import TenantCreate
from src.api import auth as auth_mod
from src.api import tenants as tmod
from src.auth.middleware import CurrentUser
from src.main import app

pytestmark = pytest.mark.unit


def _admin():
    return CurrentUser(
        user_id="root", tenant_id="__system__", email="root@x", role="system_admin",
    )


def _tenant_admin():
    return CurrentUser(
        user_id="admin@acme", tenant_id="acme", email="admin@acme", role="tenant_admin",
    )


@asynccontextmanager
async def _unlocked(*args, **kwargs):
    yield


def test_tenant_create_refuses_the_retired_database_url_field():
    with pytest.raises(ValidationError):
        TenantCreate(
            slug="acme", display_name="Acme",
            database_url="postgresql+asyncpg://" + "user:secret" + "@db/acme",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("slug, status", [("__system__", 400), ("_discover", 400), ("acme__emea", 422)])
async def test_tenant_creation_refuses_reserved_and_ambiguous_slugs(monkeypatch, slug, status):
    monkeypatch.setattr(tmod, "dedicated_advisory_lock", _unlocked)
    sys_db = AsyncMock()
    with pytest.raises(HTTPException) as refused:
        await tmod.create_tenant(
            body=TenantCreate(slug=slug, display_name="Reserved"),
            request=SimpleNamespace(client=None),
            sys_db=sys_db,
            _admin=_admin(),
        )
    assert refused.value.status_code == status
    sys_db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_tenant_creation_refuses_a_slug_the_licence_classifies_as_demo(monkeypatch):
    monkeypatch.setattr(tmod, "dedicated_advisory_lock", _unlocked)
    monkeypatch.setattr(
        tmod, "get_license_manager",
        lambda: SimpleNamespace(classify_tenant=lambda slug: "demo" if slug == "demo" else "own"),
    )
    sys_db = AsyncMock()
    with pytest.raises(HTTPException) as refused:
        await tmod.create_tenant(
            body=TenantCreate(slug="demo", display_name="Demo"),
            request=SimpleNamespace(client=None),
            sys_db=sys_db,
            _admin=_admin(),
        )
    assert refused.value.status_code == 400
    sys_db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_tenant_create_conflict_does_not_rewrite_existing_connection(monkeypatch):
    monkeypatch.setattr(tmod, "dedicated_advisory_lock", _unlocked)
    # At its licence cap a repeated installation still learns that the tenant exists.
    monkeypatch.setattr(
        tmod, "enforce_create_cap",
        AsyncMock(side_effect=HTTPException(status_code=403, detail="limit reached")),
    )
    existing = SystemTenant(
        slug="acme", display_name="Acme", encrypted_db_url=b"stored-original",
        db_schema_prefix="acme", is_active=True,
    )
    result = MagicMock()
    result.scalar_one_or_none.return_value = existing
    sys_db = AsyncMock()
    sys_db.execute = AsyncMock(return_value=result)

    with pytest.raises(HTTPException) as refused:
        await tmod.create_tenant(
            body=TenantCreate(slug="acme", display_name="Acme again"),
            request=SimpleNamespace(client=None),
            sys_db=sys_db,
            _admin=_admin(),
        )

    assert refused.value.status_code == 409
    assert existing.encrypted_db_url == b"stored-original"
    sys_db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "expected_limit", "expected_offset"),
    [("", 100, 0), ("?limit=25&offset=50", 25, 50)],
)
async def test_list_tenants_applies_a_bounded_page(query, expected_limit, expected_offset):
    from shared.db.session import get_system_db
    from src.auth.middleware import require_system_admin

    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    sys_db = AsyncMock()
    sys_db.execute = AsyncMock(return_value=result)

    async def system_session():
        yield sys_db

    app.dependency_overrides[require_system_admin] = lambda: _admin()
    app.dependency_overrides[get_system_db] = system_session
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            response = await client.get(f"/api/v1/tenants{query}")
    finally:
        app.dependency_overrides.pop(require_system_admin, None)
        app.dependency_overrides.pop(get_system_db, None)

    assert response.status_code == 200
    statement = sys_db.execute.await_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "LIMIT" in sql and "OFFSET" in sql
    assert expected_limit in compiled.params.values()
    assert expected_offset in compiled.params.values() or expected_offset == 0


@pytest.mark.asyncio
async def test_tenant_list_endpoint_rejects_an_unbounded_page_size():
    from shared.db.session import get_system_db
    from src.auth.middleware import require_system_admin

    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    sys_db = AsyncMock()
    sys_db.execute = AsyncMock(return_value=result)

    async def system_session():
        yield sys_db

    app.dependency_overrides[require_system_admin] = lambda: _admin()
    app.dependency_overrides[get_system_db] = system_session
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            response = await client.get("/api/v1/tenants?limit=1000")
    finally:
        app.dependency_overrides.pop(require_system_admin, None)
        app.dependency_overrides.pop(get_system_db, None)

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_login_audit_records_the_forwarded_client_address(monkeypatch):
    from shared.config.settings import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1, raising=False)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "", raising=False)

    tenant_db = AsyncMock()
    tenant_db.commit = AsyncMock()
    tenant_db.rollback = AsyncMock()
    sys_db = AsyncMock()
    sys_db.commit = AsyncMock()
    sys_db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None)))

    async def tenant_session(_slug):
        yield tenant_db

    async def system_session():
        yield sys_db

    audit_mock = AsyncMock()
    chain = AuthChain([SimpleNamespace(name="local", authenticate=AsyncMock(return_value=None))])
    monkeypatch.setattr("src.api.auth.get_tenant_db", tenant_session)
    monkeypatch.setattr("src.api.auth.get_system_db", system_session)
    monkeypatch.setattr("src.api.auth.get_auth_chain", lambda: chain)
    monkeypatch.setattr("src.api.auth.audit", audit_mock)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("172.18.0.4", 40000)),
        base_url="http://testserver",
    ) as client:
        response = await client.post(
            "/api/v1/auth/login",
            json={"tenant_id": "acme", "email": "user@acme.test", "password": "wrong"},
            headers={"X-Forwarded-For": "198.51.100.24"},
        )

    assert response.status_code == 401
    assert audit_mock.await_args.kwargs["ip_address"] == "198.51.100.24"


@pytest.mark.asyncio
async def test_tenant_admin_clears_only_its_workspace_lockout(monkeypatch):
    """Bug-14255: an administrator can release a tenant's login failures."""
    sys_db = AsyncMock()
    result = MagicMock()
    result.rowcount = 2
    sys_db.execute = AsyncMock(return_value=result)
    sys_db.commit = AsyncMock()

    async def system_session():
        yield sys_db

    monkeypatch.setattr("src.api.auth.get_system_db", system_session)
    audit_mock = AsyncMock()
    monkeypatch.setattr("src.api.auth.system_audit", audit_mock)
    request = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))

    response = await auth_mod.clear_login_lockouts(
        request=request, email="user@acme.test", tenant_id=None,
        current_user=_tenant_admin(),
    )

    assert response == {"status": "cleared", "scope": "acme", "cleared": 2}
    sys_db.execute.assert_awaited_once()
    sys_db.commit.assert_awaited_once()
    assert audit_mock.await_args.kwargs["action"] == "auth.lockout_cleared"

    with pytest.raises(HTTPException) as refused:
        await auth_mod.clear_login_lockouts(
            request=request, email=None, tenant_id="other",
            current_user=_tenant_admin(),
        )
    assert refused.value.status_code == 403


def test_audit_client_address_trusts_only_verified_internal_gateway_header():
    """Bug-14957: only a verified internal gateway header supplies the audit address."""
    from starlette.requests import Request
    from shared.middleware.internal_bypass import (
        LOGIN_CLIENT_ADDRESS_HEADER,
        internal_request_headers,
    )
    from shared.middleware.rate_limiter import audit_client_address

    def request(headers):
        return Request({
            "type": "http",
            "client": ("172.18.0.4", 40000),
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        })

    internal = request({
        **internal_request_headers(),
        LOGIN_CLIENT_ADDRESS_HEADER: "198.51.100.8",
    })
    assert audit_client_address(internal) == "198.51.100.8"

    spoofed = request({LOGIN_CLIENT_ADDRESS_HEADER: "203.0.113.99"})
    assert audit_client_address(spoofed) != "203.0.113.99"
