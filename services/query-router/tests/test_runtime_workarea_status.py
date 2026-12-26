"""Read-only runtime workarea capacity view for system administrators."""
from __future__ import annotations

import types
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from shared.auth.middleware import CurrentUser, get_current_user
from shared.db.runtime import RuntimeDatabaseUnavailable
from src.api import workarea_status
from src.main import app


def _user(role: str, tenant_id: str) -> CurrentUser:
    return CurrentUser(user_id="u@x.com", tenant_id=tenant_id, email="u@x.com", role=role, roles=[role])


def _factory(rows=(), *, error=None):
    class _Session:
        async def execute(self, _statement):
            if error is not None:
                raise error
            return types.SimpleNamespace(all=lambda: rows)

    @asynccontextmanager
    async def _open():
        yield _Session()

    async def _resolve(_explicit):
        return _open

    return _resolve


async def _get(user: CurrentUser):
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        ) as client:
            return await client.get("/api/v1/admin/runtime-workarea")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_system_admin_reads_limits_when_there_are_no_generations(monkeypatch):
    observed = datetime(2026, 10, 23, tzinfo=timezone.utc)
    capacity = types.SimpleNamespace(
        reserved_bytes=0, reserved_entries=0, active_builds=0, updated_at=observed,
    )
    monkeypatch.setattr(
        workarea_status, "session_factory_or_default",
        _factory([(capacity, None, None, None, None, observed)]),
    )
    response = await _get(_user("system_admin", "__system__"))
    assert response.status_code == 200
    body = response.json()
    limits = workarea_status.workarea_limits()
    assert body["reserved_entries"] == body["active_builds"] == body["stuck_builds"] == 0
    assert body["max_bytes"] == limits.max_bytes
    assert body["max_live_entries"] == limits.max_live_entries
    assert body["states"] == dict.fromkeys(
        ("BUILDING", "PUBLISHED", "EVICTING", "RETIRED"),
        {"count": 0, "oldest_age_seconds": None},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("role,tenant", [("tenant_admin", "t1"), ("system_admin", "t1"), ("viewer", "t1")])
async def test_only_a_system_admin_may_read_the_shared_workarea(monkeypatch, role, tenant):
    monkeypatch.setattr(workarea_status, "session_factory_or_default", _factory())
    response = await _get(_user(role, tenant))
    assert response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unconfigured", "connect", "query", "missing_ledger"])
async def test_unavailable_runtime_database_is_a_typed_503(monkeypatch, failure):
    async def _down(_explicit):
        raise RuntimeDatabaseUnavailable("runtime database is not configured")

    factory = {
        "unconfigured": _down,
        "connect": _factory(error=OSError("connection refused")),
        "query": _factory(error=OperationalError(None, None, Exception("runtime unavailable"))),
        "missing_ledger": _factory(),
    }[failure]
    monkeypatch.setattr(workarea_status, "session_factory_or_default", factory)
    response = await _get(_user("system_admin", "__system__"))
    assert response.status_code == 503
    assert response.json()["detail"]["error_type"] == "runtime_database_unavailable"
