"""Bug-10511: the startup gate migrates the runtime schema before Core serves."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import startup_migrations
from shared.security.credential_crypto import encrypt_str


@pytest.fixture(autouse=True)
def _no_tenants(monkeypatch):
    monkeypatch.setattr(startup_migrations, "refresh_system_snapshot", AsyncMock())
    monkeypatch.setattr(
        startup_migrations, "_tenant_migration_targets",
        AsyncMock(return_value=[("acme", encrypt_str("t-url"))]),
    )
    monkeypatch.setattr(startup_migrations, "normalize_tenant_db_url", lambda url, slug: url)


def _settings(monkeypatch, url: str) -> None:
    monkeypatch.setattr(
        startup_migrations,
        "get_settings",
        lambda: SimpleNamespace(RUNTIME_MIGRATION_DATABASE_URL=url),
    )


@pytest.mark.asyncio
async def test_gate_migrates_runtime_after_system_with_the_owner_dsn(monkeypatch):
    _settings(monkeypatch, "postgresql+asyncpg://owner@db/tessallite_runtime")
    calls = []
    monkeypatch.setattr(
        startup_migrations,
        "_run_alembic",
        lambda mode, *, tenant_slug="", database_url="": calls.append((mode, database_url)),
    )

    await startup_migrations.migrate_before_serve()

    assert calls == [
        ("system", ""),
        ("runtime", "postgresql+asyncpg://owner@db/tessallite_runtime"),
        ("tenant", "t-url"),
    ]


@pytest.mark.asyncio
async def test_runtime_migration_failure_refuses_to_serve(monkeypatch):
    _settings(monkeypatch, "postgresql+asyncpg://owner@db/tessallite_runtime")

    def fake_run(mode, *, tenant_slug="", database_url=""):
        if mode == "runtime":
            raise startup_migrations.AlembicMigrationError(
                phase="runtime", tenant_slug="", target_revision="runtime@head", stderr="boom"
            )

    monkeypatch.setattr(startup_migrations, "_run_alembic", fake_run)
    with pytest.raises(startup_migrations.AlembicMigrationError):
        await startup_migrations.migrate_before_serve()


@pytest.mark.asyncio
async def test_unconfigured_runtime_database_is_skipped(monkeypatch):
    _settings(monkeypatch, "")
    calls = []
    monkeypatch.setattr(
        startup_migrations,
        "_run_alembic",
        lambda mode, *, tenant_slug="", database_url="": calls.append(mode),
    )

    await startup_migrations.migrate_before_serve()

    assert calls == ["system", "tenant"]
