"""F-RC-05: startup migration failures retain safe, actionable diagnostics."""
from __future__ import annotations

import asyncio
import logging
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import httpx
from cryptography.fernet import InvalidToken

import pytest

from src import startup_migrations
from src.api import admin
from shared.security.credential_crypto import encrypt_str


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["system", "runtime", "tenant"])
async def test_migration_allows_event_loop_progress(monkeypatch, mode):
    from src.auth.middleware import CurrentUser

    loop = asyncio.get_running_loop()
    progressed = threading.Event()

    def upgrade(*args, **kwargs):
        loop.call_soon_threadsafe(progressed.set)
        assert progressed.wait(2), "migration blocked the event loop"
        return {"status": "ok"}

    monkeypatch.setattr(admin, "_run_alembic", upgrade)
    monkeypatch.setattr(admin, "get_settings", lambda: SimpleNamespace(RUNTIME_MIGRATION_DATABASE_URL="runtime"))
    request = SimpleNamespace(headers={}, state=SimpleNamespace(migration_deadline=loop.time() + 5))
    operator = CurrentUser(user_id="root", tenant_id="__system__", email="root@example.test", role="system_admin")
    if mode == "tenant":
        tenant = SimpleNamespace(slug="acme-demo", encrypted_db_url=b"fixture")
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: tenant)))
        monkeypatch.setattr(admin, "decrypt_str", lambda _: "postgresql+asyncpg://user@host/test")
        monkeypatch.setattr(admin, "_tenant_schema_at_head", AsyncMock(return_value=False))
        await admin.migrate_tenant(tenant.slug, request, db, current_user=operator)
    else:
        await getattr(admin, f"migrate_{mode}")(request, current_user=operator)
    assert progressed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["authorization", "discovery", "readiness", "alembic"])
async def test_migration_deadline_covers_preparation_and_execution(monkeypatch, phase):
    """Bug-17013: the HTTP deadline applies before Alembic starts."""
    from src import migration_runner
    from src.auth.middleware import CurrentUser, get_current_user
    from src.main import app
    from shared.config import bootstrap

    async def get_user():
        if phase == "authorization":
            await asyncio.Event().wait()
        return CurrentUser(user_id="root", tenant_id="__system__", email="root@example.test", role="system_admin")

    async def discover(_query):
        if phase == "discovery":
            await asyncio.Event().wait()
        tenant = SimpleNamespace(slug="demo", encrypted_db_url=b"fixture")
        return SimpleNamespace(scalar_one_or_none=lambda: tenant)

    async def readiness(**_kwargs):
        if phase == "readiness":
            await asyncio.Event().wait()
        # Spend some of the request budget in an asynchronously blocked probe.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.Event().wait(), 0.2)
        return False

    async def system_db():
        yield SimpleNamespace(execute=discover)

    allocations = []

    def run(command, *, timeout, **_kwargs):
        allocations.append(timeout)
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setitem(bootstrap._SNAPSHOT, "control.admin_timeout", 1)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, get_user)
    monkeypatch.setitem(app.dependency_overrides, admin.get_system_db, system_db)
    monkeypatch.setattr(admin, "decrypt_str", lambda _: "postgresql+asyncpg://user@host/test")
    monkeypatch.setattr(admin, "_tenant_schema_at_head", readiness)
    monkeypatch.setattr(migration_runner, "find_alembic_ini", lambda: "alembic.ini")
    monkeypatch.setattr(migration_runner.subprocess, "run", run)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await asyncio.wait_for(client.post("/api/v1/admin/migrate/tenant/demo"), 3)
        if phase == "alembic":
            stale = await client.post(
                "/api/v1/admin/migrate/system",
                headers={"X-Tessallite-Migration-Budget-Seconds": "2"},
            )
            assert stale.status_code == 409

    if phase == "alembic":
        assert response.status_code == 504
        assert "Verify database completion" in response.json()["detail"]
        (remaining,) = allocations
        assert 0 < remaining < 0.9
    else:
        assert response.status_code == 503
        assert "exceeded control.admin_timeout" in response.json()["detail"]
        assert allocations == []


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["decrypt", "normalise"])
async def test_tenant_migration_preparation_returns_safe_readiness_refusal(monkeypatch, caplog, phase):
    from src.main import app
    from src.auth.middleware import CurrentUser, get_current_user

    tenant = SimpleNamespace(slug="tenant-a", encrypted_db_url=b"unreadable")
    db = AsyncMock()
    rows = MagicMock()
    rows.scalar_one_or_none.return_value = tenant
    db.execute.return_value = rows
    migrate = MagicMock()
    monkeypatch.setattr(admin, "_run_alembic", migrate)
    if phase == "decrypt":
        monkeypatch.setattr(admin, "decrypt_str", MagicMock(side_effect=InvalidToken()))
    else:
        monkeypatch.setattr(admin, "decrypt_str", lambda _encrypted: "postgresql://user:private-marker@host/db")
        monkeypatch.setattr(admin, "normalize_tenant_db_url", MagicMock(side_effect=ValueError("invalid postgresql://user:private-marker@host/db")))

    async def system_db():
        yield db

    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user_id="root", tenant_id="__system__", email="root@example.test", role="system_admin",
    )
    app.dependency_overrides[admin.get_system_db] = system_db
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            response = await client.post("/api/v1/admin/migrate/tenant/tenant-a")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(admin.get_system_db, None)
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["condition"] == "tenant_database_unavailable"
    assert detail["tenant_slug"] == "tenant-a"
    assert "credentials" in detail["cause"] and "keys" in detail["cause"]
    assert "system-admin" in detail["message"]
    migrate.assert_not_called()
    assert "private-marker" not in response.text + caplog.text
    assert "unreadable" not in response.text + caplog.text


def test_admin_alembic_failure_logs_phase_target_and_redacted_stderr(
    monkeypatch, caplog
):
    """The admin migration path keeps error text but emits no DSN component."""
    failure = SimpleNamespace(
        returncode=1,
        stderr=(
            "asyncpg: connection refused for "
            "postgresql+asyncpg://dbuser:do-not-log@db.internal:5432/tessallite"
            "\nrevision 0212 failed"
        ),
    )
    from src import migration_runner
    monkeypatch.setattr(migration_runner, "find_alembic_ini", lambda: "alembic.ini")
    monkeypatch.setattr(migration_runner, "system_snapshot_get", lambda _key: 30)
    monkeypatch.setattr(migration_runner.subprocess, "run", lambda *args, **kwargs: failure)

    with caplog.at_level(logging.ERROR, logger=migration_runner.logger.name):
        with pytest.raises(admin.AlembicMigrationError):
            admin._run_alembic(
                "tenant",
                tenant_slug="acme-demo",
                database_url="postgresql+asyncpg://dbuser:do-not-log@db.internal:5432/tessallite",
            )

    message = caplog.text
    assert "phase=tenant" in message
    assert "tenant=acme-demo" in message
    assert "target=tenant@head" in message
    assert "revision 0212 failed" in message
    assert "<redacted-dsn>" in message
    for dsn_component in (
        "postgresql+asyncpg://",
        "dbuser",
        "do-not-log",
        "db.internal",
        "5432",
        "tessallite",
    ):
        assert dsn_component not in message


@pytest.mark.asyncio
async def test_startup_gate_logs_safe_alembic_failure_before_refusing_to_serve(
    monkeypatch, caplog
):
    """A failed tenant is logged and refused while healthy service continues."""
    monkeypatch.setattr(startup_migrations, "_tenant_schema_at_head", AsyncMock(return_value=False))
    failure = admin.AlembicMigrationError(
        phase="tenant",
        tenant_slug="acme-demo",
        target_revision="tenant@head",
        stderr=(
            "password leak candidate "
            "postgresql+asyncpg://dbuser:do-not-log@db.internal:5432/tessallite "
            "AlembicError: revision 0223 failed"
        ),
    )

    async def targets():
        return [("acme-demo", encrypt_str("postgresql+asyncpg://localhost/disposable"))]

    async def refresh_snapshot():
        return None

    monkeypatch.setattr(startup_migrations, "_tenant_migration_targets", targets)
    monkeypatch.setattr(startup_migrations, "refresh_system_snapshot", refresh_snapshot)

    def fake_run(phase, **_kwargs):
        if phase == "tenant":
            raise failure

    monkeypatch.setattr(startup_migrations, "_run_alembic", fake_run)

    with caplog.at_level(logging.ERROR, logger=startup_migrations.logger.name):
        await startup_migrations.migrate_before_serve()

    message = caplog.text
    assert "phase=tenant" in message
    assert "tenant=acme-demo" in message
    assert "target=tenant@head" in message
    assert "AlembicError: revision 0223 failed" in message
    assert "<redacted-dsn>" in message
    for dsn_component in (
        "postgresql+asyncpg://",
        "dbuser",
        "do-not-log",
        "db.internal",
        "5432",
        "tessallite",
    ):
        assert dsn_component not in message
    assert "access_refused=true" in message
    assert "repair=system-admin-tenant-migration" in message
