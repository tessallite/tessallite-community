"""Bug-10223: a tenant being deleted (deletion_started_at set) admits no new
work. A disabled tenant remains available for system administration.

Every tenant session acquisition, on every replica, re-reads the tenant
registry through ``_resolve_tenant_dsn``; the refusal lives there.
"""
from __future__ import annotations

import types
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from shared.db import session as db_session
from shared.db.tenant_readiness import TenantReadinessError


def _registry(tenant):
    result = MagicMock()
    result.scalar_one_or_none.return_value = tenant
    sys_db = MagicMock()
    sys_db.execute = AsyncMock(return_value=result)

    @asynccontextmanager
    async def _session():
        yield sys_db

    return _session


def _tenant(deleting: bool, is_active: bool = True):
    return types.SimpleNamespace(
        slug="acme", is_active=is_active, encrypted_db_url=b"x",
        db_schema_prefix="acme",
        deletion_started_at="2026-09-23T00:00:00Z" if deleting else None,
    )


@pytest.mark.asyncio
async def test_tenant_being_deleted_is_refused_with_a_typed_503(monkeypatch):
    monkeypatch.setattr(db_session, "SystemSessionLocal", _registry(_tenant(True)))
    decrypt = MagicMock(return_value="postgresql://u:p@h/db")
    monkeypatch.setattr(db_session, "_decrypt_db_url", decrypt)
    with pytest.raises(TenantReadinessError) as exc_info:
        await db_session._resolve_tenant_dsn("acme")
    assert exc_info.value.status_code == 503
    assert "being deleted" in str(exc_info.value.detail)


def test_a_request_for_a_workspace_that_does_not_exist_is_not_found(monkeypatch):
    """Bug-19558: one answer for every route that opens a workspace session."""
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setattr(db_session, "SystemSessionLocal", _registry(None))
    app = FastAPI()
    app.add_middleware(db_session.TenantRequestSessionMiddleware)

    async def gone():
        return await db_session.get_tenant_session_factory("gone")

    @app.get("/users")
    async def users(db=Depends(gone)):
        return []

    @app.get("/profile")
    async def profile():
        async for _db in db_session.get_tenant_db("gone"):
            return []

    client = TestClient(app)
    for path in ("/users", "/profile"):
        answer = client.get(path)
        assert (answer.status_code, answer.json()) == (404, {"detail": "Tenant not found"})


@pytest.mark.asyncio
async def test_disabled_tenant_is_only_available_for_administration(monkeypatch):
    monkeypatch.setattr(
        db_session, "SystemSessionLocal", _registry(_tenant(False, is_active=False)),
    )
    monkeypatch.setattr(
        db_session, "_decrypt_db_url", MagicMock(return_value="postgresql://u:p@h/db"),
    )
    with pytest.raises(db_session.TenantDisabledError):
        await db_session._resolve_tenant_dsn("acme")
    _url, schema = await db_session._resolve_tenant_dsn("acme", allow_disabled=True)
    assert schema == '"acme_meta"'
