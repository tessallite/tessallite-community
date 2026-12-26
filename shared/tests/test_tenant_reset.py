"""A failed demo reset must retain the previous tenant and its data."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import create_async_engine

from shared import tenant_reset


def test_migration_helper_uses_the_reset_connection(tmp_path: Path, monkeypatch):
    calls = []
    monkeypatch.setattr(tenant_reset.command, "upgrade", lambda config, revision: calls.append(
        (config.attributes.copy(), revision)
    ))
    connection = object()
    tenant_reset.run_tenant_migrations(
        "demo", connection, alembic_ini=tmp_path / "alembic.ini",
    )
    assert calls == [({
        "connection": connection,
        "migrate_mode": "tenant",
        "tenant_slug": "demo",
    }, "tenant@head")]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_at", ["delete", "schemas", "insert", "migration", None])
async def test_reset_keeps_old_tenant_usable_on_each_failure(tmp_path: Path, monkeypatch, fail_at):
    """The row, schema data and migration work share one rollback boundary."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'reset.db'}")
    registry = tmp_path / "registry.db"

    @event.listens_for(engine.sync_engine, "connect")
    def attach_registry(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("ATTACH DATABASE ? AS tess_system", (str(registry),))
        cursor.close()

    async with engine.begin() as conn:
        await conn.execute(text("""
            CREATE TABLE tess_system.tenants (
                id CHAR(32) PRIMARY KEY, slug VARCHAR(64) UNIQUE NOT NULL,
                display_name VARCHAR(255) NOT NULL, encrypted_db_url BLOB NOT NULL,
                db_schema_prefix VARCHAR(64) NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                is_active BOOLEAN NOT NULL, deletion_started_at DATETIME, sessions_closing_since DATETIME,
                is_builtin_demo BOOLEAN NOT NULL DEFAULT 0
            )
        """))
        await conn.execute(text("CREATE TABLE tess_system.tenant_data (value TEXT NOT NULL)"))
        await conn.execute(text("""
            INSERT INTO tess_system.tenants
                (id, slug, display_name, encrypted_db_url, db_schema_prefix, is_active)
            VALUES ('old-id', 'demo', 'Old tenant', X'01', 'demo', 1)
        """))
        await conn.execute(text("INSERT INTO tess_system.tenant_data VALUES ('old data')"))
        if fail_at == "delete":
            await conn.execute(text("""
                CREATE TRIGGER tess_system.fail_delete BEFORE DELETE ON tenants
                BEGIN SELECT RAISE(ABORT, 'injected delete failure'); END
            """))

    async def replace_schemas(conn, _slug):
        await conn.execute(text("DELETE FROM tess_system.tenant_data"))
        if fail_at == "schemas":
            raise RuntimeError("injected schema failure")
        await conn.execute(text("INSERT INTO tess_system.tenant_data VALUES ('fresh data')"))

    def migrate(_slug, conn):
        conn.execute(text("INSERT INTO tess_system.tenant_data VALUES ('migrated')"))
        if fail_at == "migration":
            raise RuntimeError("injected migration failure")

    monkeypatch.setattr(tenant_reset, "create_async_engine", lambda *_args, **_kwargs: engine)
    monkeypatch.setattr(tenant_reset, "_drop_and_recreate_schemas", replace_schemas)
    evict = AsyncMock()
    monkeypatch.setattr(tenant_reset, "evict_tenant_engine", evict)
    if fail_at == "insert":
        def fail_encrypt(*_args):
            raise RuntimeError("injected insert failure")

        monkeypatch.setattr(tenant_reset, "_encrypt", fail_encrypt)

    try:
        key = Fernet.generate_key().decode()
        if fail_at is None:
            await tenant_reset.reset_tenant_storage(
                "demo", "test-dsn", key, "New tenant", migrate=migrate, log_prefix="[test]",
            )
        else:
            with pytest.raises(Exception, match="injected"):
                await tenant_reset.reset_tenant_storage(
                    "demo", "test-dsn", key, "New tenant",
                    migrate=migrate, log_prefix="[test]",
                )
        async with engine.connect() as conn:
            row = (await conn.execute(text(
                "SELECT slug, display_name, is_active FROM tess_system.tenants WHERE slug = 'demo'"
            ))).one()
            data = (await conn.execute(text(
                "SELECT value FROM tess_system.tenant_data ORDER BY value"
            ))).scalars().all()
        if fail_at is None:
            assert tuple(row) == ("demo", "New tenant", 1)
            assert data == ["fresh data", "migrated"]
            evict.assert_awaited_once_with("demo")
        else:
            assert tuple(row) == ("demo", "Old tenant", 1)
            assert data == ["old data"]
            evict.assert_not_awaited()
    finally:
        await engine.dispose()
