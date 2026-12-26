"""Prove the fast test setup creates exactly the ORM's PostgreSQL schema."""
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import create_async_engine

from shared.db.models import TenantBase
from .schema_setup import (
    TenantSchemaPool, create_tenant_tables, schema_catalog as _catalog, tenant_tables,
)
from .test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured"),
]



async def test_batched_schema_matches_create_all_and_remains_isolated():
    engine = create_async_engine(_DB_URL)
    reference, batched, selected = (f"schema_speed_{uuid.uuid4().hex}" for _ in range(3))
    roots = ("personas", "user_access_bindings")
    selected_names = {table.name for table in tenant_tables(roots)}
    assert selected_names == {
        "personas", "user_access_bindings", "projects", "models",
        "data_targets", "project_connections", "llm_provider_configs",
    }
    with pytest.raises(KeyError):
        tenant_tables(("not_a_tenant_table",))
    try:
        # Roll back all schemas at the end, including on an assertion failure.
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                for schema in (reference, batched, selected):
                    await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
                    await connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
                    if schema == reference:
                        await connection.run_sync(TenantBase.metadata.create_all)
                    elif schema == batched:
                        await create_tenant_tables(connection)
                    else:
                        await create_tenant_tables(connection, tables=roots)
                # Qualify catalog output consistently for both schemas.
                await connection.execute(text("SET LOCAL search_path TO pg_catalog"))
                expected = await _catalog(connection, reference)
                assert expected[0], "the reference schema must contain objects"
                assert await _catalog(connection, batched) == expected
                actual = await _catalog(connection, selected)
                assert {name for name, kind in actual[0] if kind == "r"} == selected_names
                # Every included object's complete definition must match the
                # full ORM schema, including cyclic FKs, indexes and sequences.
                for full_rows, selected_rows in zip(expected, actual, strict=True):
                    names = {row[0] for row in selected_rows}
                    assert selected_rows == [row for row in full_rows if row[0] in names]
                await connection.execute(text(
                    f'INSERT INTO "{reference}".projects (id, slug, display_name, is_active) '
                    "VALUES (:id, 'only-reference', 'Reference', true)"
                ), {"id": uuid.uuid4()})
                assert (await connection.execute(text(
                    f'SELECT count(*) FROM "{reference}".projects'
                ))).scalar_one() == 1
                assert (await connection.execute(text(
                    f'SELECT count(*) FROM "{batched}".projects'
                ))).scalar_one() == 0
                assert (await connection.execute(text(
                    f'SELECT count(*) FROM "{selected}".projects'
                ))).scalar_one() == 0
            finally:
                await transaction.rollback()
            assert (await connection.execute(text(
                "SELECT count(*) FROM pg_namespace WHERE nspname IN (:a, :b, :c)"
            ), {"a": reference, "b": batched, "c": selected})).scalar_one() == 0
    finally:
        await engine.dispose()


async def test_incomplete_fixture_fails_even_when_application_catches_db_error():
    with pytest.raises(AssertionError, match="Incomplete test schema.*kpis"):
        async with _isolated_schema(tables=("projects",)) as (factory, _schema):
            async with factory() as db:
                try:
                    await db.execute(text("SELECT count(*) FROM kpis"))
                except ProgrammingError:
                    # Simulate an optional application's fallback. The harness
                    # must still reject the missing fixture instead of passing.
                    await db.rollback()


async def test_reused_schema_resets_committed_rows_and_sequences_without_weakening_transactions():
    pool = TenantSchemaPool()
    # Transaction/reset semantics need a real cyclic FK graph and sequence,
    # not 117 unrelated tables. Full-schema borrowers still check every table.
    tables = ("models", "kpis")
    try:
        async with _isolated_schema(pool=pool, tables=tables) as (factory, schema):
            async with factory() as writer:
                from .test_versioning_consistency_db import _seed_model
                model_id = await _seed_model(writer)
                await writer.commit()
                # An independent physical connection sees actual COMMIT.
                async with factory() as reader:
                    assert (await reader.execute(text(
                        "SELECT id FROM models WHERE id=:id"
                    ), {"id": model_id})).scalar_one() == model_id
                table_oid = (await writer.execute(text("SELECT 'models'::regclass::oid"))).scalar_one()
                sequences = (await writer.execute(text(
                    "SELECT sequencename, start_value FROM pg_sequences WHERE schemaname=:s"
                ), {"s": schema})).all()
                assert sequences
                for name, start in sequences:
                    assert (await writer.execute(text(f'SELECT nextval(\'"{name}"\')'))).scalar_one() == start
                # An aborted transaction and nontransactional sequence advances
                # must not leak to the next borrower either.
                with pytest.raises(IntegrityError):
                    await writer.execute(text(
                        "INSERT INTO models (id, project_id, slug, display_name, seed) "
                        "VALUES (:id, :missing, 'invalid', 'Invalid', 'test')"
                    ), {"id": uuid.uuid4(), "missing": uuid.uuid4()})
                await writer.rollback()
        async with _isolated_schema(pool=pool, tables=tables) as (factory, again):
            assert again == schema
            async with factory() as reader:
                assert (await reader.execute(text("SELECT 'models'::regclass::oid"))).scalar_one() == table_oid
                assert (await reader.execute(text("SELECT count(*) FROM models"))).scalar_one() == 0
                assert (await reader.execute(text("SELECT count(*) FROM projects"))).scalar_one() == 0
                for name, start in sequences:
                    assert (await reader.execute(text(f'SELECT nextval(\'"{name}"\')'))).scalar_one() == start
                with pytest.raises(IntegrityError):
                    await reader.execute(text(
                        "INSERT INTO models (id, project_id, slug, display_name, seed) "
                        "VALUES (:id, :missing, 'invalid', 'Invalid', 'test')"
                    ), {"id": uuid.uuid4(), "missing": uuid.uuid4()})
                await reader.rollback()
            async with _isolated_schema(pool=pool, tables=tables) as (_other, nested_schema):
                assert nested_schema != schema
        # A failed test still releases an empty schema after cleanup.
        with pytest.raises(RuntimeError, match="test failed"):
            async with _isolated_schema(pool=pool, tables=tables) as (factory, _):
                async with factory() as writer:
                    await _seed_model(writer)
                    await writer.commit()
                raise RuntimeError("test failed")
        async with _isolated_schema(pool=pool, tables=tables) as (factory, _):
            async with factory() as reader:
                assert (await reader.execute(text("SELECT count(*) FROM projects"))).scalar_one() == 0
        # DDL-changing tests must explicitly choose the fresh fixture.
        with pytest.raises(AssertionError, match="changed schema definitions"):
            async with _isolated_schema(pool=pool, tables=tables) as (factory, _):
                async with factory() as writer:
                    await writer.execute(text("ALTER TABLE projects ADD COLUMN leaked integer"))
                    await writer.commit()
    finally:
        await pool.close()
