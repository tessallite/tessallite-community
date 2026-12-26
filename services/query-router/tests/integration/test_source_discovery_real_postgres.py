"""Source catalogue lookup and profiling on a real PostgreSQL connection."""
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from shared.connector_qualify import render_source_relation
from shared.source_introspection import discover_tables, profile_table
from test_field_compatibility_persona_surface_real_postgres import (
    _TENANT, _isolated_schema, _real_encrypted_credentials,
)


@asynccontextmanager
async def _source_namespace(suffix: str):
    """Yield the source connection, a tenant session and a source schema of its own."""
    async with _isolated_schema() as (factory, schema):
        source = SimpleNamespace(
            connection_type="postgresql", config={}, encrypted_credentials=_real_encrypted_credentials(),
        )
        namespace = schema + suffix
        async with factory() as db:
            db.info["tenant_id"] = _TENANT
            conn = await db.connection()
            await conn.exec_driver_sql(f'CREATE SCHEMA "{namespace}"')
            await db.commit()
            try:
                yield source, db, namespace
            finally:
                conn = await db.connection()
                await conn.exec_driver_sql(f'DROP SCHEMA "{namespace}" CASCADE')
                await db.commit()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_search_and_profile_materialized_view_with_literal_dots():
    async with _source_namespace(".sales") as (source, db, namespace):
        name = "zz_orders.2024"
        ref = render_source_relation("postgresql", None, namespace, name)
        conn = await db.connection()
        await conn.exec_driver_sql(
            f"CREATE MATERIALIZED VIEW {ref} AS SELECT * FROM (VALUES (1), (1), (2)) AS t(id)"
        )
        await db.commit()
        result = await discover_tables(
            source, schema=namespace, table_filter=name, tenant_session=db,
        )
        assert result == {"tables": [
            {"schema": namespace, "table": name, "type": "MATERIALIZED VIEW"},
        ], "truncated": False}
        assert not (await discover_tables(
            source, schema=namespace, table_filter="zz%", tenant_session=db,
        ))["tables"]
        columns, count = await profile_table(source, schema=namespace, table=name, tenant_session=db)
        assert count == 3
        assert [(c["column_name"], c["approx_distinct"]) for c in columns] == [("id", 2)]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_profile_keeps_other_counts_when_one_column_cannot_be_counted():
    """Bug-14605, Bug-18834: a column whose values fail to compute loses only its own cardinality."""
    async with _source_namespace("_profile") as (source, db, namespace):
        ref = render_source_relation("postgresql", None, namespace, "readings")
        conn = await db.connection()
        await conn.exec_driver_sql(
            f"CREATE VIEW {ref} AS SELECT id, 100 / (id - 1) AS rejected_value "
            "FROM generate_series(1, 2) AS t(id)"
        )
        await db.commit()
        columns, count = await profile_table(source, schema=namespace, table="readings", tenant_session=db)
        by_name = {column["column_name"]: column for column in columns}
        assert count == 2
        assert by_name["id"]["approx_distinct"] == 2
        assert "cardinality_skip_reason" not in by_name["id"]
        assert by_name["rejected_value"]["approx_distinct"] is None
        assert by_name["rejected_value"]["cardinality_skip_reason"]
