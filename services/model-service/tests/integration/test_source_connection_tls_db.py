"""Exercise source TLS through the production connection paths with PostgreSQL."""
from __future__ import annotations

import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url

from shared.db.models import ProjectConnection
from shared.security.credential_crypto import encrypt_json
from shared.source_executor import execute_routed_query
from shared.source_introspection import test_connection_raw as check_connection
from shared.source_pool import close_all_pools, reset_pool_manager_state
from shared.source_schema_discovery import discover_schemas
from shared.tests.real_pg import registered_tenant_authority

_DB_URL = os.getenv("TESSALLITE_VERSIONING_DB_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no disposable PostgreSQL URL configured"),
]


@pytest.mark.asyncio
async def test_required_tls_refuses_plaintext_after_connection_edit(monkeypatch):
    url = make_url(_DB_URL)
    creds = {
        "host": url.host,
        "port": url.port or 5432,
        "database": url.database,
        "user": url.username,
        "password": url.password,
    }
    project_id = uuid4()
    conn = ProjectConnection(
        id=uuid4(),
        project_id=project_id,
        connection_type="postgresql",
        encrypted_credentials=encrypt_json(creds),
        config={},
    )
    async with registered_tenant_authority(_DB_URL, monkeypatch) as tenant_id:
        session = SimpleNamespace(info={"tenant_id": tenant_id})
        try:
            rows, _, _ = await execute_routed_query(conn, "SHOW ssl", tenant_session=session)
            assert rows == [{"ssl": "off"}], "the disposable source must have TLS disabled"
            assert "public" in (await discover_schemas(conn, tenant_session=session))["schemas"]

            conn.config = {"ssl_mode": "require"}
            with pytest.raises(ConnectionError, match="rejected SSL upgrade"):
                await execute_routed_query(conn, "SELECT 1", tenant_session=session)
            with pytest.raises(ConnectionError, match="rejected SSL upgrade"):
                await discover_schemas(conn, tenant_session=session)

            for connector in ("postgresql", "redshift"):
                ok, detail = await check_connection(
                    connector, creds, conn.config, tenant_session=session, project_id=project_id,
                )
                assert not ok and "rejected SSL upgrade" in detail
        finally:
            await close_all_pools()
            reset_pool_manager_state()
