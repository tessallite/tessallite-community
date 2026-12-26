"""Tenant readiness checks share the schema lock; only a migration excludes them (Bug-12335)."""
from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL", "")


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.skipif(not _DB_URL, reason="requires PostgreSQL")
async def test_readiness_waits_only_for_a_migration_not_for_other_checks():
    """Bug-12335 / Bug-13289: no-op migration decisions retain the readiness lock."""
    from shared.db.tenant_readiness import ensure_tenant_schema_ready, migration_scripts, required_tenant_revision
    from src.migration_runner import tenant_schema_at_head

    engine = create_async_engine(_DB_URL)
    slug = f"readiness_{uuid4().hex[:10]}"
    schema = f"{slug}_meta"
    lock_key = f"tessallite:alembic:{schema}"
    holder = None
    try:
        async with engine.begin() as admin:
            await admin.execute(text(f'CREATE SCHEMA "{schema}"'))
            await admin.execute(text(f'CREATE TABLE "{schema}".alembic_version (version_num varchar(64))'))
            await admin.execute(text(f'INSERT INTO "{schema}".alembic_version VALUES (:v)'),
                                {"v": required_tenant_revision()})

        def checks():
            return (
                ensure_tenant_schema_ready(engine, tenant_slug=slug, quoted_schema=f'"{schema}"',
                                          operation="readiness lock test"),
                tenant_schema_at_head(tenant_slug=slug, database_url=_DB_URL),
            )

        async def hold(mode: str):
            connection = await engine.connect()
            await connection.begin()
            await connection.execute(text(f"SELECT {mode}(hashtextextended(:k, 0))"), {"k": lock_key})
            return connection

        # Another readiness check is mid-transaction: this one must not wait for it.
        holder = await hold("pg_advisory_xact_lock_shared")
        _, current = await asyncio.wait_for(asyncio.gather(*checks()), timeout=5)
        assert current is True
        await holder.rollback(); await holder.close(); holder = None

        # A migration holds the lock: the check waits until the migration commits.
        holder = await hold("pg_advisory_xact_lock")
        pending = [asyncio.create_task(check) for check in checks()]
        await asyncio.sleep(1.0)
        assert all(not task.done() for task in pending), "a revision check bypassed the migration lock"
        await holder.commit(); await holder.close(); holder = None
        _, current = await asyncio.wait_for(asyncio.gather(*pending), timeout=5)
        assert current is True

        # An older or unrecognised state, and an empty record, are not at head.
        async with engine.begin() as admin:
            await admin.execute(text(f'UPDATE "{schema}".alembic_version SET version_num = :v'),
                                {"v": "unrecognised_fixture_revision"})
        assert not await tenant_schema_at_head(tenant_slug=slug, database_url=_DB_URL)
        async with engine.begin() as admin:
            await admin.execute(text(f'DELETE FROM "{schema}".alembic_version'))
        assert not await tenant_schema_at_head(tenant_slug=slug, database_url=_DB_URL)
    finally:
        if holder is not None:
            await holder.close()
        async with engine.begin() as admin:
            await admin.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
