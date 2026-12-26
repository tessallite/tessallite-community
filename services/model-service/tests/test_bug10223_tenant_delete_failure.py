"""Bug-10223: a tenant deletion whose schema drop cannot finish leaves an
operator-visible, retryable state: 503, tenant still disabled, registry row
kept, 'tenant.delete_incomplete' audited. The drop runs with a bounded
lock_timeout so it drains in-flight work instead of hanging."""
from __future__ import annotations

import types
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit


def _engine(executed, fail: bool):
    conn = MagicMock()

    async def _execute(stmt, *a, **k):
        executed.append(str(stmt))
        if fail and "DROP SCHEMA" in str(stmt):
            raise TimeoutError("lock timeout")

    conn.execute = _execute

    @asynccontextmanager
    async def _begin():
        yield conn

    engine = MagicMock()
    engine.begin = _begin
    engine.dispose = AsyncMock()
    return engine


async def _delete(fail: bool):
    from src.api import tenants

    tenant = types.SimpleNamespace(
        id=uuid.uuid4(), slug="acme", display_name="Acme", is_active=True,
        encrypted_db_url=b"x",
    )
    result = MagicMock()
    result.scalar_one_or_none.return_value = tenant
    sys_db = MagicMock()
    sys_db.execute = AsyncMock(return_value=result)
    sys_db.flush = AsyncMock()
    sys_db.commit = AsyncMock()
    sys_db.delete = AsyncMock()
    executed: list[str] = []
    audit = AsyncMock()
    request = MagicMock()
    request.client.host = "127.0.0.1"
    request.headers = {}
    admin = MagicMock(email="sysadmin@x.com")
    with (
        patch.object(tenants, "system_audit", audit),
        patch.object(tenants, "evict_tenant_engine", AsyncMock()),
        patch.object(tenants, "decrypt_str", MagicMock(return_value="postgresql://h/db")),
        patch.object(tenants, "normalize_tenant_db_url", MagicMock(return_value="postgresql+asyncpg://h/db")),
        patch.object(tenants, "create_async_engine", MagicMock(return_value=_engine(executed, fail))),
    ):
        outcome = None
        try:
            await tenants.delete_tenant("acme", request, sys_db, admin)
        except HTTPException as exc:
            outcome = exc
    return tenant, sys_db, audit, executed, outcome


@pytest.mark.asyncio
async def test_failed_drop_leaves_a_disabled_retryable_tenant():
    tenant, sys_db, audit, executed, exc = await _delete(fail=True)
    assert exc is not None and exc.status_code == 503
    assert "Retry the deletion" in exc.detail
    assert tenant.is_active is False
    sys_db.delete.assert_not_awaited()
    actions = [c.kwargs["action"] for c in audit.await_args_list]
    assert actions == ["tenant.delete", "tenant.delete_incomplete"]
    assert executed[0].startswith("SET LOCAL lock_timeout")


@pytest.mark.asyncio
async def test_successful_drop_removes_the_tenant():
    tenant, sys_db, audit, executed, exc = await _delete(fail=False)
    assert exc is None
    sys_db.delete.assert_awaited_once_with(tenant)
    assert [s for s in executed if "DROP SCHEMA" in s] == [
        'DROP SCHEMA IF EXISTS "acme_meta" CASCADE',
        'DROP SCHEMA IF EXISTS "acme_aggregates" CASCADE',
    ]


@pytest.mark.asyncio
async def test_bug10233_the_whole_drop_is_bounded_by_one_deadline(monkeypatch):
    """Two DROPs that each wait below the limit but together exceed it are
    cancelled at the overall deadline: 503, tenant kept, schemas untouched."""
    import asyncio

    from src.api import tenants

    monkeypatch.setattr(
        tenants, "get_settings",
        lambda: types.SimpleNamespace(TENANT_DELETE_DRAIN_TIMEOUT_SECONDS=1),
    )
    executed: list[str] = []
    conn = MagicMock()

    async def _slow(stmt, *a, **k):
        executed.append(str(stmt))
        if "DROP SCHEMA" in str(stmt):
            await asyncio.sleep(0.7)  # each wait < 1s, together > 1s

    conn.execute = _slow

    @asynccontextmanager
    async def _begin():
        yield conn

    engine = MagicMock()
    engine.begin = _begin
    engine.dispose = AsyncMock()
    tenant = types.SimpleNamespace(
        id=uuid.uuid4(), slug="acme", display_name="Acme", is_active=True,
        encrypted_db_url=b"x",
    )
    result = MagicMock()
    result.scalar_one_or_none.return_value = tenant
    sys_db = MagicMock()
    sys_db.execute = AsyncMock(return_value=result)
    sys_db.flush = AsyncMock()
    sys_db.commit = AsyncMock()
    sys_db.delete = AsyncMock()
    request = MagicMock()
    request.client.host = "127.0.0.1"
    request.headers = {}
    with (
        patch.object(tenants, "system_audit", AsyncMock()),
        patch.object(tenants, "evict_tenant_engine", AsyncMock()),
        patch.object(tenants, "decrypt_str", MagicMock(return_value="postgresql://h/db")),
        patch.object(tenants, "normalize_tenant_db_url", MagicMock(return_value="x")),
        patch.object(tenants, "create_async_engine", MagicMock(return_value=engine)),
    ):
        started = asyncio.get_running_loop().time()
        with pytest.raises(HTTPException) as exc_info:
            await tenants.delete_tenant("acme", request, sys_db, MagicMock(email="s@x.com"))
        elapsed = asyncio.get_running_loop().time() - started
    assert exc_info.value.status_code == 503
    assert elapsed < 1.5, "the deletion outlived its overall deadline"
    sys_db.delete.assert_not_awaited()
