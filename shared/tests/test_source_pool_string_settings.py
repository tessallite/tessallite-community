"""Verify the source pool and rendered string literals agree on a real server."""
from types import SimpleNamespace
from urllib.parse import unquote, urlparse

import pytest
import pytest_asyncio

from shared import source_executor, source_introspection, source_pool
from shared.connector_qualify import quote_literal
from shared.tests.real_pg import require_real_pg_urls, registered_tenant_authority


@pytest.fixture
def postgres_endpoint():
    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    endpoint = urlparse(url)
    return {
        "host": endpoint.hostname,
        "port": endpoint.port or 5432,
        "database": unquote(endpoint.path.lstrip("/")),
        "user": unquote(endpoint.username),
        "password": unquote(endpoint.password or ""),
    }


@pytest_asyncio.fixture
async def source_pools(monkeypatch):
    monkeypatch.setattr(source_pool, "system_snapshot_get", lambda _key: 30)
    try:
        yield
    finally:
        await source_pool.close_all_pools()
        source_pool.reset_pool_manager_state()


@pytest.mark.asyncio
async def test_pooled_postgres_preserves_literal_with_legacy_default(
    postgres_endpoint, source_pools, monkeypatch,
):
    create_pool = source_pool.asyncpg.create_pool

    def legacy_string_pool(**kwargs):
        return create_pool(**kwargs, server_settings={"standard_conforming_strings": "off"})

    monkeypatch.setattr(source_pool.asyncpg, "create_pool", legacy_string_pool)
    monkeypatch.setattr(source_executor, "_decrypt", lambda _blob: postgres_endpoint)
    connection = SimpleNamespace(
        connection_type="postgresql", encrypted_credentials=b"fixture", config={},
    )
    value = "That's a folder\\"
    literal = quote_literal("postgresql", value)
    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    async with registered_tenant_authority(url, monkeypatch) as tenant_id:
        for _ in range(2):
            rows, _, _ = await source_executor.execute_routed_query(
                connection, f"SELECT {literal} AS value", tenant_slug=tenant_id,
            )
            assert rows == [{"value": value}]
        connection.connection_type = "redshift"
        with pytest.raises(ValueError, match="reports postgresql.*configured as redshift"):
            await source_executor.execute_routed_query(connection, "SELECT 1", tenant_slug=tenant_id)


@pytest.mark.asyncio
async def test_connection_test_rejects_wrong_postgres_wire_dialect(postgres_endpoint, source_pools):
    session = SimpleNamespace(info={"tenant_id": "string-settings"})
    ok, detail = await source_introspection.test_connection_raw(
        "redshift", postgres_endpoint, {}, tenant_session=session,
    )
    assert not ok
    assert detail and "reports postgresql" in detail and "configured as redshift" in detail
