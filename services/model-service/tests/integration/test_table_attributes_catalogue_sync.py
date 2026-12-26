"""Bug-12710 / Bug-12763: source catalogue to sync API on disposable PostgreSQL."""
from __future__ import annotations

import os
import types
import uuid
from urllib.parse import unquote, urlsplit
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from shared.db.models import ModelTable
from ..conftest import TEST_MODEL_ID, TEST_PROJECT_ID, async_gen_from, make_mock_db
from .test_table_attribute_delete_db import _seed
from .test_versioning_consistency_db import _isolated_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.environ.get("TESSALLITE_VERSIONING_DB_URL"),
                       reason="TESSALLITE_VERSIONING_DB_URL is not set"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("producer", ["discovery", "profiling"])
@pytest.mark.parametrize("relation", ["declared_bits", "expression_bits"])
async def test_postgresql_bit_columns_synchronize_from_source_catalogue(
    client, override_auth, monkeypatch, producer, relation,
):
    """Bug-12710: inferred bit widths stay strings through the sync API."""
    # Sync is a modeller operation. Use a real authorised human identity;
    # this package deliberately restores the real RBAC dependency.
    override_auth.role = "tenant_admin"
    override_auth.roles = ["tenant_admin"]
    import os
    from contextlib import asynccontextmanager

    import asyncpg
    from shared import source_introspection, source_pool
    from shared.connector_qualify import quote_identifier
    from shared.type_family import parse_scalar_type
    from sqlglot import exp

    dsn = os.environ["TESSALLITE_VERSIONING_DB_URL"]
    connection = await asyncpg.connect(dsn.replace("postgresql+asyncpg://", "postgresql://"))
    schema = "sync_bits_" + uuid.uuid4().hex
    quoted = quote_identifier("postgresql", schema)
    try:
        await connection.execute(f"CREATE SCHEMA {quoted}")
        await connection.execute(f"CREATE TABLE {quoted}.declared_bits (one bit(1), eight bit(8))")
        await connection.execute(f"INSERT INTO {quoted}.declared_bits VALUES (B'1', B'01010011')")
        await connection.execute(f"CREATE VIEW {quoted}.expression_bits AS SELECT B'101' & B'111' AS bits")

        @asynccontextmanager
        async def acquire(*_args, **_kwargs):
            yield connection

        monkeypatch.setattr(source_pool, "acquire_source_connection", acquire)
        kwargs = {"schema": schema, "table": relation,
                  "tenant_session": types.SimpleNamespace(info={"tenant_id": str(uuid.uuid4())})}
        creds = {"host": "isolated-fixture", "port": 5432, "database": "fixture"}
        if producer == "discovery":
            columns = await source_introspection._discover_columns_pg(creds, {}, **kwargs)
        else:
            columns, count = await source_introspection._profile_pg(creds, {}, **kwargs)
            assert count == 1

        table_id = uuid.uuid4()
        table = ModelTable(id=table_id, model_id=TEST_MODEL_ID, source_id=uuid.uuid4(),
                           table_type="fact", physical_name=f"{schema}.{relation}", alias=relation)
        db = make_mock_db()
        db.get = AsyncMock(return_value=table)
        empty = MagicMock()
        empty.scalars.return_value.all.return_value = []
        db.execute = AsyncMock(return_value=empty)
        with (
            patch("src.api.table_attributes.get_tenant_db", async_gen_from(db)),
            patch("src.api.table_attributes.ensure_model_in_project", new=AsyncMock()),
        ):
            response = await client.post(
                f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/tables/{table_id}/sync-columns",
                json=columns,
            )
        assert response.status_code == 204, response.text
        persisted = {call.args[0].column_name: call.args[0].data_type for call in db.add.call_args_list}
        assert persisted == ({"bits": "bit varying"} if relation == "expression_bits"
                             else {"one": "bit(1)", "eight": "bit(8)"})
        assert all(parse_scalar_type(declaration).this == exp.DataType.Type.TEXT
                   for declaration in persisted.values())
        assert parse_scalar_type("BIT").this == exp.DataType.Type.BIT
        from shared.semantic.hierarchy_resolver import effective_member_caption_sql
        for name, declaration in persisted.items():
            column = quote_identifier("postgresql", name)
            expression = effective_member_caption_sql(column, column, caption_data_type=declaration, key_data_type=declaration)
            caption = await connection.fetchval(f"SELECT {expression} FROM {quoted}.{relation}")
            assert caption == {"bits": "101", "one": "1", "eight": "01010011"}[name]
        for declaration in ["boolean", "BIT"]:
            expression = effective_member_caption_sql("value", "value", caption_data_type=declaration, key_data_type=declaration)
            assert await connection.fetchval(f"SELECT {expression} FROM (VALUES (TRUE)) AS t(value)") == "True"
        db.commit.assert_awaited_once()
    finally:
        await connection.execute(f"DROP SCHEMA IF EXISTS {quoted} CASCADE")
        await connection.close()


async def test_read_only_catalogue_profiles_comparable_columns_and_preserves_unknown_keys(
    tenant_schema_pool, monkeypatch, caplog,
):
    import asyncpg

    from shared import source_executor
    from shared.connector_qualify import quote_identifier
    from shared.db.models import ModelColumn
    from shared.security.credential_crypto import encrypt_json
    from shared.source_introspection import discover_columns, profile_table
    from shared.source_pool import close_all_pools, reset_pool_manager_state
    from src.api._model_lock import acquire_model_definition_lock
    from src.api.table_attributes import ColumnSyncItem, sync_columns

    dsn = os.environ["TESSALLITE_VERSIONING_DB_URL"].replace("postgresql+asyncpg://", "postgresql://")
    address = urlsplit(dsn)
    source = await asyncpg.connect(dsn)
    suffix = uuid.uuid4().hex
    schema, role = f"profile_{suffix}", f"reader_{suffix}"
    schema_sql, role_sql = (quote_identifier("postgresql", name) for name in (schema, role))
    password = uuid.uuid4().hex
    metric_names = [f"metric{i}" for i in range(11)]
    metric_definitions = ", ".join(f"{name} integer" for name in metric_names)
    monkeypatch.setenv("PROFILE_MAX_DISTINCT_COLUMNS", "20")
    monkeypatch.setattr(source_executor, "_SOURCE_AUDIT", True)
    caplog.set_level("INFO", logger="shared.source_executor")
    try:
        await source.execute(f"CREATE ROLE {role_sql} LOGIN PASSWORD '{password}'")
        await source.execute(f"CREATE SCHEMA {schema_sql}")
        await source.execute(f"CREATE TABLE {schema_sql}.customers (id integer PRIMARY KEY)")
        await source.execute(f"INSERT INTO {schema_sql}.customers VALUES (1)")
        await source.execute(
            f"CREATE TABLE {schema_sql}.orders ("
            f"id integer PRIMARY KEY, customer_id integer REFERENCES {schema_sql}.customers, "
            f"label text, payload json, extra json[], numbers integer[], {metric_definitions})"
        )
        await source.execute(
            f"INSERT INTO {schema_sql}.orders "
            f"SELECT i, 1, 'open', '{{}}', ARRAY['{{}}'::json], ARRAY[1], {', '.join(['i'] * len(metric_names))} "
            "FROM generate_series(1, 2) AS i"
        )
        await source.execute(f"CREATE TABLE {schema_sql}.without_columns ()")
        for _ in range(3):
            await source.execute(f"INSERT INTO {schema_sql}.without_columns DEFAULT VALUES")
        await source.execute(f"GRANT USAGE ON SCHEMA {schema_sql} TO {role_sql}")
        await source.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema_sql} TO {role_sql}")

        tenant = types.SimpleNamespace(info={"tenant_id": f"tenant-{suffix}"})
        connection = types.SimpleNamespace(
            id=uuid.uuid4(), project_id=uuid.uuid4(), connection_type="postgresql", config={},
            encrypted_credentials=encrypt_json({
                "host": address.hostname, "port": address.port or 5432,
                "database": unquote(address.path.removeprefix("/")), "user": role, "password": password,
            }),
        )
        fetch = asyncpg.Connection.fetch
        probes = 0
        batch_widths = []

        async def insert_between_batches(conn, sql, *args, **kwargs):
            nonlocal probes
            if "COUNT(DISTINCT " not in sql or f"{schema_sql}.\"orders\"" not in sql:
                return await fetch(conn, sql, *args, **kwargs)
            probes += 1
            rows = await fetch(conn, sql, *args, **kwargs)
            batch_widths.append(len(rows[0]) - 1)
            if len(batch_widths) == 1:
                await source.execute(
                    f"INSERT INTO {schema_sql}.orders VALUES "
                    f"(3, 1, 'closed', '{{}}', ARRAY['{{}}'::json], ARRAY[2], "
                    f"{', '.join(['3'] * len(metric_names))})"
                )
            return rows

        monkeypatch.setattr(asyncpg.Connection, "fetch", insert_between_batches)
        columns, count = await profile_table(connection, schema=schema, table="orders", tenant_session=tenant)
        by_name = {column["column_name"]: column for column in columns}
        assert count == 2
        assert await source.fetchval(f"SELECT COUNT(*) FROM {schema_sql}.orders") == 3
        assert by_name["id"]["approx_distinct"] == 2
        assert all(by_name[name]["approx_distinct"] == 2 for name in metric_names)
        assert probes <= 9
        assert 1 < len(batch_widths) <= 4 and max(batch_widths) > 1
        assert by_name["id"]["is_primary_key"] is True
        assert by_name["customer_id"]["is_foreign_key"] is True
        assert by_name["label"]["approx_distinct"] == by_name["numbers"]["approx_distinct"] == 1
        for name in ("payload", "extra"):
            assert by_name[name]["approx_distinct"] is None
            assert by_name[name]["cardinality_skip_reason"]
        assert any(
            "introspect.sql.start" in message and f"connection={connection.id}" in message
            and "purpose=introspect" in message and "sql=SELECT COUNT(" in message
            for message in caplog.messages
        )
        assert await profile_table(
            connection, schema=schema, table="without_columns", tenant_session=tenant,
        ) == ([], 3)

        # Column-only access can discover the granted column without enough
        # authority to account for all columns in a source key.
        await source.execute(f"REVOKE SELECT ON {schema_sql}.orders FROM {role_sql}")
        await source.execute(f"GRANT SELECT (customer_id) ON {schema_sql}.orders TO {role_sql}")
        columns = await discover_columns(connection, schema=schema, table="orders", tenant_session=tenant)
        customer_column = next(column for column in columns if column["column_name"] == "customer_id")
        assert "is_primary_key" not in customer_column
        # This sync exercises key reconciliation. Collation refresh is a
        # separate request to the query router.
        customer_column.pop("source_collation", None)

        async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
            async with factory() as db:
                project, model, _, fact, _, stored, _ = await _seed(db)
                await acquire_model_definition_lock(db, model.id)
                stored.is_primary_key = True
                await db.commit()

                async def tenant_db(_tenant_id):
                    yield db

                with patch("src.api.table_attributes.get_tenant_db", tenant_db):
                    await sync_columns(
                        project.id, model.id, fact.id, [ColumnSyncItem(**customer_column)],
                        current_user=types.SimpleNamespace(tenant_id=tenant.info["tenant_id"]),
                    )
            async with factory() as db:
                assert (await db.get(ModelColumn, stored.id)).is_primary_key is True
    finally:
        try:
            await close_all_pools()
        finally:
            reset_pool_manager_state()
        try:
            await source.execute(f"DROP SCHEMA IF EXISTS {schema_sql} CASCADE")
            await source.execute(f"DROP ROLE IF EXISTS {role_sql}")
        finally:
            await source.close()
