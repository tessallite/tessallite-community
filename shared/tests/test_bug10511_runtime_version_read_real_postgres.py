"""Bug-10511: the runtime application role can read the runtime schema revision.

Readiness compares ``receipts.alembic_version`` with the image's
``runtime@head`` through the application-role DSN, so the runtime baseline
grants that role SELECT on the ledger (and only that).

Opt-in: point
``TESSALLITE_RUNTIME_MIGRATION_TEST_DB_URL`` at a disposable PostgreSQL database
with owner rights, and set ``RUNTIME_APP_ROLE`` to an existing role. The
database is migrated and left at the runtime head.
Test escape: readiness only ran SELECT 1, so no test read the ledger as the app
role. Guard: this file plus shared/tests/test_service_readiness.py. Tier: T2.
"""
from __future__ import annotations

import os
import subprocess
import sys
import asyncio
import importlib.util
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine
from shared.connector_qualify import quote_identifier

_URL = os.environ.get("TESSALLITE_RUNTIME_MIGRATION_TEST_DB_URL", "").strip()
_APP_ROLE = os.environ.get("RUNTIME_APP_ROLE", "").strip()

pytestmark = pytest.mark.skipif(
    not _URL or not _APP_ROLE,
    reason=(
        "set TESSALLITE_RUNTIME_MIGRATION_TEST_DB_URL to a disposable PostgreSQL "
        "database and RUNTIME_APP_ROLE to an existing role"
    ),
)

_MIGRATIONS = Path(__file__).resolve().parents[1] / "db" / "migrations"
_TESSALLITE = _MIGRATIONS.parents[2]


def _alembic(*args: str) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "DATABASE_URL": _URL,
        "MIGRATE_MODE": "runtime",
        "RUNTIME_APP_ROLE": _APP_ROLE,
        "PYTHONPATH": os.pathsep.join([str(_TESSALLITE), str(_TESSALLITE.parent)]),
    }
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=_MIGRATIONS, env=env, capture_output=True, text=True, timeout=300,
    )


def _sql(statement: str, **params):
    engine = create_engine(_URL.replace("+asyncpg", "+psycopg2"))
    try:
        with engine.begin() as conn:
            result = conn.execute(text(statement), params)
            return result.all() if result.returns_rows else None
    finally:
        engine.dispose()


_RUNTIME_HEAD = "0321_runtime_migration_audit"


def _can_read_ledger() -> bool:
    return _sql(
        "SELECT has_table_privilege(:role, 'receipts.alembic_version', 'SELECT')",
        role=_APP_ROLE,
    ) == [(True,)]


def test_app_role_reads_the_runtime_revision_and_cannot_change_it():
    if _sql("SELECT 1 FROM pg_roles WHERE rolname = :r", r=_APP_ROLE) != [(1,)]:
        pytest.skip(f"role {_APP_ROLE!r} does not exist on this server")

    up = _alembic("upgrade", "runtime@head")
    assert up.returncode == 0, up.stderr[-2000:]
    assert _sql("SELECT version_num FROM receipts.alembic_version") == [
        (_RUNTIME_HEAD,)
    ]
    assert _can_read_ledger()

    # Receipt access must not extend to the administrator's migration history.
    for role in {_APP_ROLE, os.environ.get("RUNTIME_CLEANUP_ROLE", "").strip()} - {""}:
        assert _sql(
            "SELECT has_table_privilege(:role, 'receipts.migration_audit_events', "
            "'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')",
            role=role,
        ) == [(False,)], role

    # The readiness query itself, run as the app role (schema USAGE included).
    assert _sql(
        f'SET LOCAL ROLE "{_APP_ROLE}"; '
        "SELECT version_num FROM receipts.alembic_version"
    ) == [(_RUNTIME_HEAD,)]
    # SELECT only: the app role cannot move the ledger.
    assert _sql(
        "SELECT has_table_privilege(:role, 'receipts.alembic_version', 'UPDATE')",
        role=_APP_ROLE,
    ) == [(False,)]


@pytest.mark.parametrize("kind", ["plain", "quoted", "absent", "empty"])
def test_runtime_ledger_grants_quote_role_identifiers(monkeypatch, kind):
    """Bug-10592: run the baseline's grants against a disposable DB.

    All objects and unique test roles are rolled back; no live runtime schema
    or application role may be supplied as this opt-in scratch database.
    """
    spec = importlib.util.spec_from_file_location("runtime_grants", _MIGRATIONS / "versions/0321_runtime_baseline.py")
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    role = "rowsec_" + uuid.uuid4().hex[:12]
    if kind == "quoted":
        role += '\"dollar$$:bind'
    monkeypatch.setenv("RUNTIME_APP_ROLE", "" if kind == "empty" else role)

    async def verify():
        engine = create_async_engine(_URL)
        try:
            async with engine.connect() as conn:
                transaction = await conn.begin()
                try:
                    await conn.execute(text("CREATE SCHEMA IF NOT EXISTS receipts"))
                    await conn.execute(text("CREATE TABLE IF NOT EXISTS receipts.alembic_version (version_num text)"))
                    if kind in {"plain", "quoted"}:
                        await conn.exec_driver_sql("CREATE ROLE " + quote_identifier("postgresql", role))
                    def apply(sync_connection):
                        with monkeypatch.context() as scoped:
                            scoped.setattr(migration.op, "get_bind", lambda: sync_connection)
                            migration._grant("RUNTIME_APP_ROLE", (
                                "USAGE ON SCHEMA receipts",
                                "SELECT ON TABLE receipts.alembic_version",
                            ))
                    await conn.run_sync(apply)
                    if kind in {"plain", "quoted"}:
                        privileges = (await conn.execute(text(
                            "SELECT has_table_privilege(:role, 'receipts.alembic_version', 'SELECT'), "
                            "has_table_privilege(:role, 'receipts.alembic_version', 'UPDATE')"
                        ), {"role": role})).one()
                        assert privileges == (True, False)
                finally:
                    await transaction.rollback()
        finally:
            await engine.dispose()
    asyncio.run(verify())
