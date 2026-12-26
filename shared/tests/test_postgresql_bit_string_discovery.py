"""Discovery declarations must preserve bit-string captions at execution."""
from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from urllib.parse import urlparse
import uuid

import asyncpg
import pytest

from shared import source_introspection, source_pool
from shared.semantic.hierarchy_resolver import effective_member_caption_sql
from shared.tests.real_pg import require_real_pg_urls


@pytest.mark.asyncio
@pytest.mark.parametrize("declaration,key,display,expected", [
    ("bit(1)", "0", "1", "1"),
    ("bit(8)", "00000000", "00101010", "00101010"),
    ("boolean", "false", "true", "True"),
])
@pytest.mark.parametrize("role", ["key", "display"])
@pytest.mark.parametrize("discovery", ["columns", "profile"])
async def test_discovered_captions_execute_with_bit_strings_and_booleans(
    monkeypatch, declaration, key, display, expected, role, discovery,
):
    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    url = url.replace("postgresql+asyncpg://", "postgresql://")
    endpoint = urlparse(url)
    conn = await asyncpg.connect(url)
    schema = "caption_" + uuid.uuid4().hex
    try:
        await conn.execute(f'CREATE SCHEMA "{schema}"')
        await conn.execute(f'CREATE TABLE "{schema}".captions (k {declaration}, d {declaration})')
        await conn.execute(f"INSERT INTO \"{schema}\".captions VALUES ('{key}', '{display}')")

        @asynccontextmanager
        async def acquire(*_args, **_kwargs):
            yield conn

        monkeypatch.setattr(source_pool, "acquire_source_connection", acquire)
        discover = (source_introspection._profile_pg if discovery == "profile"
                    else source_introspection._discover_columns_pg)
        columns = await discover(
            {"user": endpoint.username, "password": endpoint.password},
            {"host": endpoint.hostname, "port": endpoint.port or 5432,
             "database": endpoint.path.lstrip("/")},
            schema=schema, table="captions",
            tenant_session=SimpleNamespace(info={"tenant_id": "caption-test"}),
        )
        if discovery == "profile":
            columns, row_count = columns
            assert row_count == 1
        types = {column["column_name"]: column["data_type"] for column in columns}
        caption_sql = effective_member_caption_sql(
            "d" if role == "display" else "NULL", "k",
            caption_data_type=types["d"], key_data_type=types["k"],
        )
        value = await conn.fetchval(f'SELECT {caption_sql} FROM "{schema}".captions')
        assert value == (expected if role == "display" else ("False" if declaration == "boolean" else key))
    finally:
        await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("display,key,expected", [("TRUE", "FALSE", "True"), ("NULL", "FALSE", "False")])
async def test_sqlserver_bit_metadata_uses_boolean_captions(display, key, expected):
    """The unparameterized SQL Server BIT tag keeps the canonical Boolean recipe."""
    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        sql = effective_member_caption_sql(display, key, caption_data_type="BIT", key_data_type="BIT")
        assert await conn.fetchval("SELECT " + sql) == expected
    finally:
        await conn.close()
