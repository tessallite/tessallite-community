"""Bug-6213 / Bug-7167: query-router connection-introspect endpoint tests.

Validates the three new endpoints that centralise connection-level
introspection (discover tables, discover columns, profile) through the
query-router, enforcing the gateway-only-data-access invariant.

Covers: happy path, project-mismatch rejection (403), connection-not-found
(404), source failure propagation (502), empty-tables edge case,
and Bug-7167 RBAC enforcement (viewer denied, modeler allowed).
"""
from __future__ import annotations

from unittest.mock import DEFAULT, AsyncMock, MagicMock, patch
from shared.tests.scoped_records import scoped_scalar
from contextlib import asynccontextmanager
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

from shared.error_sanitizer import CLIENT_MESSAGES, SourceFault

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_PROJECT_ID = uuid4()
_CONNECTION_ID = uuid4()
_TENANT = "test-tenant"


def _fake_connection(project_id=_PROJECT_ID, connection_type="postgresql"):
    conn = MagicMock()
    conn.id = _CONNECTION_ID
    conn.project_id = project_id
    conn.connection_type = connection_type
    conn.encrypted_credentials = b"encrypted"
    conn.config = {}
    return conn


def _fake_user(tenant_id=_TENANT, role="modeler"):
    user = MagicMock()
    user.tenant_id = tenant_id
    user.email = "admin@test.local"
    user.user_id = "admin@test.local"
    user.role = role
    user.capabilities = None  # non-embed user
    return user


def _fake_tenant_db_factory(mock_db):
    if isinstance(mock_db, AsyncMock) and mock_db.scalar.side_effect is None:
        mock_db.scalar = AsyncMock(
            side_effect=scoped_scalar(mock_db, default=DEFAULT), return_value=None
        )
    async def _fake_tenant_db(tenant_id):
        yield mock_db
    return _fake_tenant_db


def _noop_rbac_patch():
    """Patch ensure_project_model_access to be a no-op (passes RBAC).

    Bug-7167: the connection_introspect endpoints now call
    ensure_project_model_access inside _resolve_connection; happy-path
    tests must patch it out so they only test the endpoint logic, not the
    full RBAC stack (which is tested in its own module).
    """
    return patch(
        "src.api.connection_introspect.ensure_project_model_access",
        new_callable=AsyncMock,
    )


@pytest.fixture
def pooled_introspection_source(monkeypatch):
    from shared import source_pool
    from shared.security.credential_crypto import encrypt_json
    from src.api import connection_introspect

    credentials = {"user": "reader", "host": "fixture", "port": 5432, "database": "fixture"}
    stored = _fake_connection()
    stored.encrypted_credentials = encrypt_json(credentials)
    db = AsyncMock(info={"tenant_id": _TENANT})
    db.get.return_value = stored
    monkeypatch.setattr(connection_introspect, "get_tenant_db", _fake_tenant_db_factory(db))
    monkeypatch.setattr(connection_introspect, "ensure_project_model_access", AsyncMock())
    pool = MagicMock()
    monkeypatch.setattr(source_pool, "_acquire_with_retry", AsyncMock(return_value=pool))
    return stored, credentials, pool


def _source_checkout(settings):
    source = MagicMock()
    source.get_settings.return_value = settings
    source.fetch = AsyncMock(return_value=[(1,)])
    checkout = AsyncMock()
    checkout.__aenter__.return_value = source
    return checkout


@pytest.mark.asyncio
@pytest.mark.parametrize("connector,actual", [("postgresql", "redshift"), ("redshift", "postgresql")])
async def test_introspection_endpoints_reject_the_wrong_source_engine(
    pooled_introspection_source, connector, actual, monkeypatch,
):
    from fastapi import HTTPException
    from src.api import connection_introspect as api

    stored, credentials, pool = pooled_introspection_source
    stored.connection_type = connector
    user = _fake_user(role="admin")
    scope = {"connection_id": str(_CONNECTION_ID), "project_id": str(_PROJECT_ID)}
    stored_test = api.TestStoredConnectionRequest(**scope)
    draft_test = api.TestDraftConnectionRequest(
        project_id=str(_PROJECT_ID), connection_type=connector, credentials=credentials,
    )
    pg_settings = SimpleNamespace()
    redshift_settings = SimpleNamespace(padb_revision="fixture")
    settings = {"postgresql": pg_settings, "redshift": redshift_settings}

    def session(engine):
        conn = _source_checkout(settings[engine]).__aenter__.return_value
        conn.close = AsyncMock()
        return conn

    connections = [session(engine) for engine in (connector, connector, actual, actual)]
    connect = AsyncMock(side_effect=[*connections, PermissionError("login refused"), PermissionError("login refused")])
    monkeypatch.setattr("shared.source_pool.asyncpg.connect", connect)
    monkeypatch.setattr("shared.source_pool.system_snapshot_get", lambda _: 30)
    # An authenticated idle connection would still work after a login is revoked.
    pool.acquire.return_value = _source_checkout(settings[connector])
    assert await api.test_stored_connection(stored_test, user) == {"ok": True}
    assert await api.test_draft_connection(draft_test, user) == {"ok": True}

    message = f"The source reports {actual}, but the connection is configured as {connector}."
    for test, body in ((api.test_stored_connection, stored_test), (api.test_draft_connection, draft_test)):
        response = await test(body, user)
        assert response["ok"] is False
        assert message in response["detail"]

    for conn in connections:
        conn.close.assert_awaited_once()
    for test, body in ((api.test_stored_connection, stored_test), (api.test_draft_connection, draft_test)):
        response = await test(body, user)
        assert response["ok"] is False and "login refused" in response["detail"]

    checkout = _source_checkout(settings[actual])
    pool.acquire.return_value = checkout
    table = {"schema": "public", "table": "orders"}
    discovery = api.DiscoverTablesRequest(**scope)
    for endpoint, body in (
        (api.discover_tables_via_connection, discovery),
        (api.discover_schemas_via_connection, discovery),
        (api.discover_columns_via_connection, api.DiscoverColumnsRequest(**scope, **table)),
        (api.profile_tables_via_connection, api.ProfileRequest(**scope, tables=[table])),
    ):
        with pytest.raises(HTTPException) as exc:
            await endpoint(body, user)
        assert exc.value.status_code == 400
        assert message in exc.value.detail

    checkout.__aenter__.return_value.fetch.assert_not_awaited()
    assert checkout.__aexit__.await_count == 4


@pytest.mark.asyncio
async def test_profile_rechecks_the_source_engine_before_opening_a_recovery_snapshot(
    pooled_introspection_source,
):
    from asyncpg import UndefinedFunctionError
    from fastapi import HTTPException
    from src.api import connection_introspect as api

    _, _, pool = pooled_introspection_source
    catalog = _source_checkout(SimpleNamespace())
    catalog.__aenter__.return_value.fetch.return_value = [
        {"column_name": name, "data_type": dtype, "is_nullable": "YES",
         "numeric_precision": None, "numeric_scale": None}
        for name, dtype in (("quantity", "integer"), ("payloads", "ARRAY"))
    ]
    aggregate = _source_checkout(SimpleNamespace())
    aggregate.__aenter__.return_value.fetch.side_effect = UndefinedFunctionError()
    snapshot = _source_checkout(SimpleNamespace(padb_revision="fixture"))
    pool.acquire.side_effect = [catalog, aggregate, snapshot]
    body = api.ProfileRequest(
        connection_id=str(_CONNECTION_ID), project_id=str(_PROJECT_ID),
        tables=[{"schema": "public", "table": "orders"}],
    )

    with pytest.raises(HTTPException) as exc:
        await api.profile_tables_via_connection(body, _fake_user())
    assert exc.value.status_code == 400
    assert "The source reports redshift, but the connection is configured as postgresql." in exc.value.detail
    snapshot.__aenter__.return_value.transaction.assert_not_called()
    snapshot.__aexit__.assert_awaited_once()


# ---------------------------------------------------------------------------
# discover-tables
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_discover_tables_happy_path():
    """discover-tables returns the source_introspection result for a valid connection."""
    from src.api.connection_introspect import discover_tables_via_connection, DiscoverTablesRequest

    fake_conn = _fake_connection()
    fake_user = _fake_user()
    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)

    expected = [{"schema": "public", "table": "orders", "type": "BASE TABLE"}]

    body = DiscoverTablesRequest(
        connection_id=str(_CONNECTION_ID),
        project_id=str(_PROJECT_ID),
    )

    with (
        patch("src.api.connection_introspect.get_tenant_db",
              side_effect=_fake_tenant_db_factory(mock_db)),
        patch("src.api.connection_introspect.require_capability",
              return_value=lambda: fake_user),
        _noop_rbac_patch(),
        patch("shared.source_introspection.discover_tables",
              new_callable=AsyncMock, return_value=expected) as mock_discover,
    ):
        result = await discover_tables_via_connection(body=body, current_user=fake_user)

    mock_discover.assert_awaited_once_with(
        fake_conn, schema=None, table_filter=None, tenant_session=mock_db,
    )
    assert result == {"tables": expected, "truncated": False}


@pytest.mark.asyncio
async def test_discover_tables_with_schema_filter():
    """schema_filter is forwarded to source_introspection."""
    from src.api.connection_introspect import discover_tables_via_connection, DiscoverTablesRequest

    fake_conn = _fake_connection()
    fake_user = _fake_user()
    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)

    body = DiscoverTablesRequest(
        connection_id=str(_CONNECTION_ID),
        project_id=str(_PROJECT_ID),
        schema_filter="sales", table_filter="zz_orders",
    )

    with (
        patch("src.api.connection_introspect.get_tenant_db",
              side_effect=_fake_tenant_db_factory(mock_db)),
        _noop_rbac_patch(),
        patch("shared.source_introspection.discover_tables",
              new_callable=AsyncMock, return_value=[]) as mock_discover,
    ):
        result = await discover_tables_via_connection(body=body, current_user=fake_user)

    mock_discover.assert_awaited_once_with(
        fake_conn, schema="sales", table_filter="zz_orders", tenant_session=mock_db,
    )
    assert result == {"tables": [], "truncated": False}


@pytest.mark.asyncio
async def test_discover_tables_connection_not_found():
    """Return 404 when the connection does not exist."""
    from fastapi import HTTPException
    from src.api.connection_introspect import discover_tables_via_connection, DiscoverTablesRequest

    fake_user = _fake_user()
    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=None)

    body = DiscoverTablesRequest(
        connection_id=str(uuid4()),
        project_id=str(_PROJECT_ID),
    )

    with (
        patch("src.api.connection_introspect.get_tenant_db",
              side_effect=_fake_tenant_db_factory(mock_db)),
        pytest.raises(HTTPException) as exc_info,
    ):
        await discover_tables_via_connection(body=body, current_user=fake_user)

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_discover_tables_project_mismatch():
    """Bug-7592: a cross-project connection returns the uniform 404, not 403.

    Previously a connection that existed under a DIFFERENT project answered
    403, distinguishing "exists elsewhere" from "does not exist" (404) — an
    existence oracle. It now returns the same 404 ``Connection not found``.
    """
    from fastapi import HTTPException
    from src.api.connection_introspect import discover_tables_via_connection, DiscoverTablesRequest

    other_project = uuid4()
    fake_conn = _fake_connection(project_id=other_project)
    fake_user = _fake_user()
    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)

    body = DiscoverTablesRequest(
        connection_id=str(_CONNECTION_ID),
        project_id=str(_PROJECT_ID),
    )

    with (
        patch("src.api.connection_introspect.get_tenant_db",
              side_effect=_fake_tenant_db_factory(mock_db)),
        pytest.raises(HTTPException) as exc_info,
    ):
        await discover_tables_via_connection(body=body, current_user=fake_user)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Connection not found"


_NATIVE_MARKER = "sa-key-7f3a@corp-project.iam"


@pytest.mark.asyncio
@pytest.mark.parametrize(("raised", "fault"), [
    (RuntimeError("connection refused by db-7.corp.internal:5432"), SourceFault.UNREACHABLE),
    # A driver or SDK ValueError is foreign text, not an authored refusal.
    (ValueError(f"Could not deserialize key data for {_NATIVE_MARKER}"), SourceFault.UNKNOWN),
])
@pytest.mark.parametrize("endpoint", ["tables", "schemas", "columns", "profile"])
async def test_discovery_and_profile_source_failures_return_the_client_safe_text(endpoint, raised, fault):
    """Bug-13792: discovery and profiling reply with the sanitised text, never the native message.

    The authored refusal keeps its own text: see
    test_introspection_endpoints_reject_the_wrong_source_engine.
    """
    from fastapi import HTTPException
    from src.api import connection_introspect as api

    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=_fake_connection())
    scope = {"connection_id": str(_CONNECTION_ID), "project_id": str(_PROJECT_ID)}
    table = {"schema": "public", "table": "orders"}
    handler, target, body = {
        "tables": (api.discover_tables_via_connection, "shared.source_introspection.discover_tables",
                   api.DiscoverTablesRequest(**scope)),
        "schemas": (api.discover_schemas_via_connection, "shared.source_schema_discovery.discover_schemas",
                    api.DiscoverTablesRequest(**scope)),
        "columns": (api.discover_columns_via_connection, "shared.source_introspection.discover_columns",
                    api.DiscoverColumnsRequest(**scope, **table)),
        "profile": (api.profile_tables_via_connection, "shared.source_introspection.profile_table",
                    api.ProfileRequest(**scope, tables=[table])),
    }[endpoint]

    with (
        patch("src.api.connection_introspect.get_tenant_db",
              side_effect=_fake_tenant_db_factory(mock_db)),
        _noop_rbac_patch(),
        patch(target, new_callable=AsyncMock, side_effect=raised),
        pytest.raises(HTTPException) as exc_info,
    ):
        await handler(body, _fake_user())

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == CLIENT_MESSAGES[fault]
    assert _NATIVE_MARKER not in exc_info.value.detail


# ---------------------------------------------------------------------------
# discover-columns
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_discover_columns_happy_path():
    """discover-columns returns columns for a valid connection + table."""
    from src.api.connection_introspect import discover_columns_via_connection, DiscoverColumnsRequest

    fake_conn = _fake_connection()
    fake_user = _fake_user()
    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)

    expected = [
        {"column_name": "id", "data_type": "integer", "is_nullable": False},
        {"column_name": "name", "data_type": "varchar", "is_nullable": True},
    ]

    body = DiscoverColumnsRequest(
        connection_id=str(_CONNECTION_ID),
        project_id=str(_PROJECT_ID),
        schema="public",
        table="orders",
    )

    with (
        patch("src.api.connection_introspect.get_tenant_db",
              side_effect=_fake_tenant_db_factory(mock_db)),
        _noop_rbac_patch(),
        patch("shared.source_introspection.discover_columns",
              new_callable=AsyncMock, return_value=expected) as mock_discover,
    ):
        result = await discover_columns_via_connection(body=body, current_user=fake_user)

    mock_discover.assert_awaited_once_with(
        fake_conn, schema="public", table="orders", tenant_session=mock_db,
    )
    assert result == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("connector", "qualifiers"), [
    ("snowflake", 2), ("sqlserver", 2), ("redshift", 2), ("databricks", 2), ("databricks", 1),
    ("snowflake", 0), ("sqlserver", 0), ("databricks", 0),
])
async def test_registered_table_discovery_reads_only_the_named_relation(
    connector, qualifiers, monkeypatch,
):
    import sqlglot
    from sqlglot import exp

    from snowflake.connector.constants import FIELD_NAME_TO_ID

    from shared import source_introspection, source_introspection_databricks
    from shared.security.credential_crypto import encrypt_json
    from src.api import connection_introspect as api

    catalog, schema, table = "Sales", "Reporting", "Orders_2026"
    preview_schema = "Preview"
    session_catalog = "Default" if qualifiers == 2 else catalog
    physical_columns = {
        (catalog, schema, table): "customer_id",
        ("Default", schema, table): "default_catalog_key",
        (catalog, schema, "OrdersX2026"): "neighbor_key",
        (catalog, preview_schema, table): "preview_key",
    }

    def sql_rows(sql, parameters):
        dialect = "snowflake" if connector == "snowflake" else "tsql"
        view = sqlglot.parse_one(sql, read=dialect).find(exp.Table)
        name = physical_columns.get((view.catalog or session_catalog, *parameters))
        return [(name, "INTEGER", "NO", 10, 0)] if name else []

    class SnowflakeCursor:
        def describe(self, sql, **_options):
            relation = sqlglot.parse_one(sql, read="snowflake").find(exp.Table)
            # The first schema on the session search path has no such table.
            name = next(
                physical_columns[(session_catalog, namespace, relation.name)]
                for namespace in ("Empty", schema, preview_schema)
                if (session_catalog, namespace, relation.name) in physical_columns
            )
            return [SimpleNamespace(
                name=name, type_code=FIELD_NAME_TO_ID["FIXED"], precision=10, scale=0,
                is_nullable=False,
            )]

        def execute(self, sql, parameters, **_options):
            self.rows = sql_rows(sql, parameters)

        def fetchall(self):
            return self.rows

        def close(self):
            pass

    class SqlServerCursor:
        async def execute(self, sql, parameters):
            if "OBJECT_ID(" in sql:
                reference, name = parameters
                relation = sqlglot.parse_one(f"SELECT * FROM {reference}", read="tsql").find(exp.Table)
                parameters = (schema, name) if relation.name == name else ("", name)
            if "COLUMN_NAME" in sql and "NUMERIC_PRECISION" in sql:
                self.rows = sql_rows(sql, parameters)
                return
            tree = sqlglot.parse_one(sql, read="tsql")
            relation = tree.find(exp.Table)
            name = physical_columns.get((relation.catalog or session_catalog, *parameters))
            if relation.name == "TABLE_CONSTRAINTS":
                self.rows = [(name,)] if name else []
            else:
                self.rows = [(name, "target_collation")] if name else []

        async def fetchall(self):
            return self.rows

    class DatabricksCursor:
        def execute(self, sql):
            self.current = {
                "SELECT current_catalog()": session_catalog,
                "SELECT current_schema()": schema,
            }[sql]

        def fetchone(self):
            return (self.current,)

        def columns(self, *, catalog_name, schema_name, table_name):
            # Like the driver, treat an underscore in the table pattern as
            # matching one character, including another table's name.
            self.rows = [
                SimpleNamespace(asDict=lambda row=row: row)
                for (db, namespace, name), column in physical_columns.items()
                if db == catalog_name and namespace == schema_name
                and name.replace("X", "_") == table_name
                for row in [{
                    "TABLE_CAT": db, "TABLE_SCHEM": namespace, "TABLE_NAME": name,
                    "COLUMN_NAME": column, "TYPE_NAME": "INTEGER", "NULLABLE": 0,
                }]
            ]

        def fetchall(self):
            return self.rows

    async def snowflake_session(_creds, _config, work, _label):
        return work(SimpleNamespace(cursor=SnowflakeCursor))

    @asynccontextmanager
    async def sqlserver_session(_dsn, _timeout, _label):
        async def run(operation):
            return await operation
        yield SqlServerCursor(), run

    async def databricks_session(_creds, _config, work, _label):
        return work(DatabricksCursor())

    async def redshift_rows(_args, sql, *, connector):
        reference = sql.rpartition(" FROM TABLE ")[2]
        relation = sqlglot.parse_one(f"SELECT * FROM {reference}", read="redshift").find(exp.Table)
        name = physical_columns.get((relation.catalog or session_catalog, relation.db, relation.name))
        if name is None:
            return []
        if sql.startswith("SHOW COLUMNS"):
            return [{
                "column_name": name, "data_type": "integer", "is_nullable": "NO",
                "numeric_precision": 32, "numeric_scale": 0,
            }]
        return [{"column_name": name}]

    monkeypatch.setattr(source_introspection, "_run_snowflake_introspection", snowflake_session)
    monkeypatch.setattr(source_introspection, "_sqlserver_introspect_runner", sqlserver_session)
    monkeypatch.setattr(source_introspection_databricks, "_metadata_operation", databricks_session)
    monkeypatch.setattr(source_introspection, "fetch_introspection_pg", redshift_rows)
    conn = _fake_connection(connection_type=connector)
    conn.encrypted_credentials = encrypt_json({
        "host": "fixture", "port": 5432, "database": "Default",
        "account": "fixture", "username": "fixture", "password": "fixture",
        "server_hostname": "fixture", "http_path": "/fixture", "access_token": "fixture",
    })
    model = SimpleNamespace(id=uuid4(), project_id=_PROJECT_ID)
    source = SimpleNamespace(config={}, default_schema=preview_schema)
    registered_table = SimpleNamespace(
        physical_name=".".join((catalog, schema, table)[-(qualifiers + 1):]),
    )
    db = AsyncMock(info={"tenant_id": _TENANT})
    db.execute.return_value = SimpleNamespace(one_or_none=lambda: (registered_table, source))
    monkeypatch.setattr(api, "get_tenant_db", _fake_tenant_db_factory(db))
    monkeypatch.setattr(api, "load_authorized_model", AsyncMock(return_value=model))
    monkeypatch.setattr(api, "resolve_endpoint_connection", AsyncMock(return_value=conn))

    body = api.DiscoverModelTableColumnsRequest(
        project_id=_PROJECT_ID, model_id=model.id, model_table_id=uuid4(),
        include_metadata=connector in {"sqlserver", "redshift"},
    )
    columns = await api.discover_columns_via_connection(body, _fake_user())
    assert [column["column_name"] for column in columns] == ["customer_id"]
    if connector in {"sqlserver", "redshift"}:
        assert columns[0]["is_primary_key"] is True
        assert columns[0]["source_collation"] == (
            "target_collation" if connector == "sqlserver" else "__unknown__"
        )


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.skipif(not os.environ.get("TESSALLITE_VERSIONING_DB_URL"), reason="scratch PostgreSQL required")
@pytest.mark.parametrize("implicit_schema", [False, True])
async def test_registered_table_discovery_respects_model_authoring_scope(
    tenant_schema_pool, monkeypatch, implicit_schema,
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from shared.auth.middleware import CurrentUser, get_current_user
    from shared.db.models import DataSource, Model, ModelTable, Project, ProjectConnection, UserAccessBinding
    from shared.security.credential_crypto import encrypt_json
    from shared.source_pool import close_all_pools, reset_pool_manager_state
    from src.api import connection_introspect as api

    url = make_url(os.environ["TESSALLITE_VERSIONING_DB_URL"])
    async with tenant_schema_pool.schema(url.render_as_string(hide_password=False)) as schema:
        source_schema = "public" if implicit_schema else schema
        table_name = f"orders_{uuid4().hex}"
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        factory = async_sessionmaker(engine, expire_on_commit=False, info={"tenant_id": schema})
        modeler = CurrentUser("modeler", schema, "modeler@example.test")
        viewer = CurrentUser("viewer", schema, "viewer@example.test")
        async with factory() as db:
            await db.execute(text(f"CREATE TABLE {source_schema}.{table_name} (region_id integer NOT NULL)"))
            if implicit_schema:
                await db.execute(text(f"CREATE TABLE {schema}.{table_name} (unrelated_key integer)"))
            project = Project(slug="sales", display_name="Sales")
            db.add(project)
            await db.flush()
            connection = ProjectConnection(
                project_id=project.id, display_name="Source", connection_type="postgresql", config={},
                encrypted_credentials=encrypt_json({
                    "host": url.host, "port": url.port or 5432, "database": url.database,
                    "user": url.username, "password": url.password,
                }),
            )
            model = Model(project_id=project.id, slug="orders", display_name="Orders", seed=uuid4().hex)
            sibling = Model(project_id=project.id, slug="sibling", display_name="Sibling", seed=uuid4().hex)
            db.add_all([connection, model, sibling])
            await db.flush()
            tables = []
            for owner in (model, sibling):
                source = DataSource(
                    model_id=owner.id, project_connection_id=connection.id, source_type="postgresql",
                    display_name="Source", default_schema=schema, config={},
                )
                db.add(source)
                await db.flush()
                tables.append(ModelTable(
                    model_id=owner.id, source_id=source.id, table_type="fact",
                    physical_name=table_name if implicit_schema else f"{schema}.{table_name}",
                    alias="orders", display_name="Orders",
                ))
            db.add_all(tables + [
                UserAccessBinding(user_identity=user.user_id, project_id=project.id, model_id=model.id, role=role)
                for user, role in ((modeler, "modeler"), (viewer, "viewer"))
            ])
            await db.commit()

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        monkeypatch.setattr(api, "get_tenant_db", tenant_db)
        app = FastAPI()
        app.include_router(api.router)
        app.dependency_overrides[get_current_user] = lambda: modeler
        path = "/introspect/connection/discover-columns"
        body = {"project_id": str(project.id), "model_id": str(model.id), "model_table_id": str(tables[0].id)}
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                found = await client.post(path, json=body)
                assert found.status_code == 200, found.text
                assert found.json() == [{"column_name": "region_id", "data_type": "integer", "is_nullable": False}]
                assert (await client.post(path, json={**body, "model_table_id": str(tables[1].id)})).status_code == 404
                assert (await client.post(path, json={
                    "project_id": str(project.id), "connection_id": str(connection.id),
                    "schema": source_schema, "table": table_name,
                })).status_code == 404
                app.dependency_overrides[get_current_user] = lambda: viewer
                assert (await client.post(path, json=body)).status_code == 403
        finally:
            await close_all_pools()
            reset_pool_manager_state()
            async with engine.begin() as conn:
                await conn.execute(text(f"DROP TABLE {source_schema}.{table_name}"))
                if implicit_schema:
                    await conn.execute(text(f"DROP TABLE {schema}.{table_name}"))
            await engine.dispose()


@pytest.mark.asyncio
async def test_discover_columns_project_mismatch():
    """Bug-7592: cross-project connection access returns the uniform 404."""
    from fastapi import HTTPException
    from src.api.connection_introspect import discover_columns_via_connection, DiscoverColumnsRequest

    fake_conn = _fake_connection(project_id=uuid4())
    fake_user = _fake_user()
    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)

    body = DiscoverColumnsRequest(
        connection_id=str(_CONNECTION_ID),
        project_id=str(_PROJECT_ID),
        schema="public",
        table="orders",
    )

    with (
        patch("src.api.connection_introspect.get_tenant_db",
              side_effect=_fake_tenant_db_factory(mock_db)),
        pytest.raises(HTTPException) as exc_info,
    ):
        await discover_columns_via_connection(body=body, current_user=fake_user)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Connection not found"


# ---------------------------------------------------------------------------
# profile
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_profile_happy_path():
    """profile returns raw column metadata + row count for each table."""
    from src.api.connection_introspect import profile_tables_via_connection, ProfileRequest

    fake_conn = _fake_connection()
    fake_user = _fake_user()
    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)

    profile_columns = [
        {"column_name": "id", "data_type": "integer", "is_nullable": False, "approx_distinct": 1000},
        {"column_name": "amount", "data_type": "numeric", "is_nullable": True, "approx_distinct": 900},
    ]

    body = ProfileRequest(
        connection_id=str(_CONNECTION_ID),
        project_id=str(_PROJECT_ID),
        tables=[{"schema": "public", "table": "orders"}],
    )

    with (
        patch("src.api.connection_introspect.get_tenant_db",
              side_effect=_fake_tenant_db_factory(mock_db)),
        _noop_rbac_patch(),
        patch("shared.source_introspection.profile_table",
              new_callable=AsyncMock,
              return_value=(profile_columns, 1000)) as mock_profile,
    ):
        result = await profile_tables_via_connection(body=body, current_user=fake_user)

    mock_profile.assert_awaited_once_with(
        fake_conn, schema="public", table="orders", tenant_session=mock_db,
    )
    assert len(result) == 1
    assert result[0]["schema"] == "public"
    assert result[0]["table"] == "orders"
    assert result[0]["row_count"] == 1000
    assert result[0]["columns"] == profile_columns


@pytest.mark.asyncio
async def test_registered_tables_profile_at_the_stored_relation_on_their_own_source(monkeypatch):
    """Registered tables are profiled by id, each stored name read as written."""
    from src.api import connection_introspect as api

    model = SimpleNamespace(id=uuid4(), project_id=_PROJECT_ID)
    qualified = SimpleNamespace(id=uuid4(), physical_name="Sales.Reporting.[Orders]")
    bare = SimpleNamespace(id=uuid4(), physical_name="orders")
    sources = {qualified.id: SimpleNamespace(name="sales"), bare.id: SimpleNamespace(name="local")}
    connections = {"sales": _fake_connection(connection_type="snowflake"), "local": _fake_connection()}
    rows = iter([(qualified, sources[qualified.id]), (bare, sources[bare.id])])
    db = AsyncMock(info={"tenant_id": _TENANT})
    db.execute.side_effect = lambda _stmt: SimpleNamespace(one_or_none=lambda row=next(rows): row)
    monkeypatch.setattr(api, "get_tenant_db", _fake_tenant_db_factory(db))
    monkeypatch.setattr(api, "load_authorized_model", AsyncMock(return_value=model))
    monkeypatch.setattr(api, "resolve_endpoint_connection", AsyncMock(
        side_effect=lambda _db, source, **_kw: connections[source.name],
    ))
    body = api.ProfileModelTablesRequest(
        project_id=_PROJECT_ID, model_id=model.id, model_table_ids=[qualified.id, bare.id, qualified.id],
    )

    with patch("shared.source_introspection.profile_table", new_callable=AsyncMock,
               return_value=([], 3)) as mock_profile:
        result = await api.profile_tables_via_connection(body=body, current_user=_fake_user())

    assert [call.args[0] for call in mock_profile.await_args_list] == [
        connections["sales"], connections["local"],
    ]
    assert [{k: v for k, v in call.kwargs.items() if k != "tenant_session"}
            for call in mock_profile.await_args_list] == [
        {"catalog": "Sales", "schema": "Reporting", "table": "[Orders]"},
        {"catalog": None, "schema": None, "table": "orders"},
    ]
    assert [(r["model_table_id"], r["schema"], r["table"]) for r in result] == [
        (str(qualified.id), "Sales.Reporting", "[Orders]"),
        (str(bare.id), None, "orders"),
    ]


@pytest.mark.asyncio
async def test_profile_empty_tables_returns_empty():
    """An empty tables list returns an empty result without calling source_introspection."""
    from src.api.connection_introspect import profile_tables_via_connection, ProfileRequest

    fake_user = _fake_user()

    body = ProfileRequest(
        connection_id=str(_CONNECTION_ID),
        project_id=str(_PROJECT_ID),
        tables=[],
    )

    with patch("shared.source_introspection.profile_table",
               new_callable=AsyncMock) as mock_profile:
        result = await profile_tables_via_connection(body=body, current_user=fake_user)

    mock_profile.assert_not_awaited()
    assert result == []


@pytest.mark.asyncio
async def test_profile_project_mismatch():
    """Bug-7592: cross-project connection access during profile returns 404."""
    from fastapi import HTTPException
    from src.api.connection_introspect import profile_tables_via_connection, ProfileRequest

    fake_conn = _fake_connection(project_id=uuid4())
    fake_user = _fake_user()
    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)

    body = ProfileRequest(
        connection_id=str(_CONNECTION_ID),
        project_id=str(_PROJECT_ID),
        tables=[{"schema": "public", "table": "orders"}],
    )

    with (
        patch("src.api.connection_introspect.get_tenant_db",
              side_effect=_fake_tenant_db_factory(mock_db)),
        pytest.raises(HTTPException) as exc_info,
    ):
        await profile_tables_via_connection(body=body, current_user=fake_user)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Connection not found"


# ---------------------------------------------------------------------------
# Bug-7167 — RBAC enforcement (viewer denied at the query-router boundary)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_discover_tables_viewer_denied():
    """Bug-7167 + Bug-7592: a viewer (no modeler binding) is rejected.

    The RBAC denial now collapses to the uniform 404 ``Connection not found``
    (Bug-7592) rather than a 403 — a 403 here would confirm to an unauthorized
    caller that the connection EXISTS, which is the existence oracle Bug-7592
    closes. The connection remains inaccessible (Bug-7167 still enforced); only
    the leaked status/body changes.
    """
    from fastapi import HTTPException
    from src.api.connection_introspect import discover_tables_via_connection, DiscoverTablesRequest

    fake_conn = _fake_connection()
    fake_user = _fake_user(role="viewer")
    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)

    body = DiscoverTablesRequest(
        connection_id=str(_CONNECTION_ID),
        project_id=str(_PROJECT_ID),
    )

    with (
        patch("src.api.connection_introspect.get_tenant_db",
              side_effect=_fake_tenant_db_factory(mock_db)),
        patch(
            "src.api.connection_introspect.ensure_project_model_access",
            new_callable=AsyncMock,
            side_effect=HTTPException(status_code=403, detail="Access denied"),
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await discover_tables_via_connection(body=body, current_user=fake_user)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Connection not found"


# ---------------------------------------------------------------------------
# Bug-7157 — profile table-count cap at query-router level
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_profile_exceeds_table_cap():
    """Bug-7157: profile rejects a request exceeding PROFILE_MAX_TABLES."""
    from fastapi import HTTPException
    from src.api.connection_introspect import profile_tables_via_connection, ProfileRequest

    fake_user = _fake_user()

    body = ProfileRequest(
        connection_id=str(_CONNECTION_ID),
        project_id=str(_PROJECT_ID),
        tables=[{"schema": "public", "table": f"t{i}"} for i in range(30)],
    )

    with (
        patch.dict("os.environ", {"PROFILE_MAX_TABLES": "25"}),
        pytest.raises(HTTPException) as exc_info,
    ):
        await profile_tables_via_connection(body=body, current_user=fake_user)

    assert exc_info.value.status_code == 422
    assert "30 requested" in str(exc_info.value.detail)


# ---------------------------------------------------------------------------
# Bug-7592 [SECURITY] — existence oracle: absent vs unauthorized must be
# INDISTINGUISHABLE (identical status AND body). A 403-for-exists /
# 404-for-absent split let an unauthorized caller probe whether any given
# connection_id existed. This test fails pre-fix (unauthorized returned 403).
# ---------------------------------------------------------------------------


async def _introspect_rejection(*, conn, rbac_side_effect=None):
    """Drive discover-tables to its rejection and return (status_code, detail).

    ``conn`` is the value ``db.get`` yields (``None`` = absent connection);
    ``rbac_side_effect`` patches ``ensure_project_model_access`` (e.g. a 403
    denial) so the unauthorized path can be exercised.
    """
    from fastapi import HTTPException
    from src.api.connection_introspect import (
        discover_tables_via_connection,
        DiscoverTablesRequest,
    )

    fake_user = _fake_user(role="viewer")
    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=conn)

    body = DiscoverTablesRequest(
        connection_id=str(_CONNECTION_ID),
        project_id=str(_PROJECT_ID),
    )

    rbac_patch = patch(
        "src.api.connection_introspect.ensure_project_model_access",
        new_callable=AsyncMock,
        side_effect=rbac_side_effect,
    )
    with (
        patch("src.api.connection_introspect.get_tenant_db",
              side_effect=_fake_tenant_db_factory(mock_db)),
        rbac_patch,
        pytest.raises(HTTPException) as exc_info,
    ):
        await discover_tables_via_connection(body=body, current_user=fake_user)
    return exc_info.value.status_code, exc_info.value.detail


@pytest.mark.asyncio
async def test_bug_7592_absent_and_unauthorized_are_indistinguishable():
    """Bug-7592: an ABSENT connection and an EXISTING-but-UNAUTHORIZED
    connection return the IDENTICAL status code and response body, so the
    endpoint cannot be used as an existence oracle."""
    from fastapi import HTTPException

    # Case A: the connection does not exist at all.
    absent_status, absent_detail = await _introspect_rejection(conn=None)

    # Case B: the connection EXISTS (right project) but the caller lacks the
    # required project role — ensure_project_model_access raises 403.
    existing_conn = _fake_connection()
    unauth_status, unauth_detail = await _introspect_rejection(
        conn=existing_conn,
        rbac_side_effect=HTTPException(status_code=403, detail="Access denied"),
    )

    # The whole point: the two responses are byte-for-byte the same.
    assert absent_status == unauth_status == 404
    assert absent_detail == unauth_detail == "Connection not found"


@pytest.mark.asyncio
async def test_bug_7592_cross_project_matches_absent():
    """Bug-7592: a connection that exists under a DIFFERENT project is also
    indistinguishable from an absent one (same 404 + body)."""
    absent_status, absent_detail = await _introspect_rejection(conn=None)

    other_project_conn = _fake_connection(project_id=uuid4())
    cross_status, cross_detail = await _introspect_rejection(conn=other_project_conn)

    assert absent_status == cross_status == 404
    assert absent_detail == cross_detail == "Connection not found"


@pytest.mark.asyncio
async def test_test_stored_connection_happy_path():
    """F-014-04: stored /test delegates to source_introspection.test_connection."""
    from src.api.connection_introspect import (
        test_stored_connection,
        TestStoredConnectionRequest,
    )

    fake_conn = _fake_connection()
    fake_user = _fake_user()
    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)
    body = TestStoredConnectionRequest(
        connection_id=str(_CONNECTION_ID),
        project_id=str(_PROJECT_ID),
    )
    with (
        patch("src.api.connection_introspect.get_tenant_db",
              side_effect=_fake_tenant_db_factory(mock_db)),
        _noop_rbac_patch(),
        patch("shared.source_introspection.test_connection",
              new_callable=AsyncMock, return_value=(True, None)) as mock_test,
    ):
        result = await test_stored_connection(body=body, current_user=fake_user)
    mock_test.assert_awaited_once_with(fake_conn, tenant_session=mock_db)
    assert result == {"ok": True}


@pytest.mark.asyncio
async def test_test_draft_connection_happy_path():
    """F-014-04: draft /test-draft delegates to test_connection_raw."""
    from src.api.connection_introspect import (
        test_draft_connection,
        TestDraftConnectionRequest,
    )

    fake_user = _fake_user()
    mock_db = AsyncMock()
    body = TestDraftConnectionRequest(
        project_id=str(_PROJECT_ID),
        connection_type="postgresql",
        credentials={"host": "h", "username": "u", "password": "p"},
        config={},
    )
    with (
        patch("src.api.connection_introspect.get_tenant_db",
              side_effect=_fake_tenant_db_factory(mock_db)),
        _noop_rbac_patch(),
        patch("shared.source_introspection.test_connection_raw",
              new_callable=AsyncMock, return_value=(True, None)) as mock_raw,
    ):
        result = await test_draft_connection(body=body, current_user=fake_user)
    mock_raw.assert_awaited_once()
    assert result == {"ok": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("detail", [
    "Driver on host.example refused nested-secret; PWD=driver-echo; retry later",
    "Driver on host.example is unavailable; retry later",
])
async def test_connection_failure_keeps_diagnostics_without_secret_values(stored, detail):
    from shared import source_introspection
    from shared.security.credential_crypto import encrypt_blob
    from src.api.connection_introspect import (
        TestStoredConnectionRequest, TestDraftConnectionRequest,
        test_stored_connection, test_draft_connection,
    )

    creds = {"host": "host.example", "options": [{"password": "nested-secret"}]}
    conn = _fake_connection()
    conn.encrypted_credentials = encrypt_blob(json.dumps(creds).encode())
    db = AsyncMock()
    db.info = {}
    db.get.return_value = conn

    @asynccontextmanager
    async def no_external_audit(*_args, **_kwargs):
        yield

    with (
        patch("src.api.connection_introspect.get_tenant_db", side_effect=_fake_tenant_db_factory(db)),
        _noop_rbac_patch(),
        patch.object(source_introspection, "_audited_introspection", no_external_audit),
        patch.dict(source_introspection._TEST_DISPATCH, {"postgresql": AsyncMock(side_effect=RuntimeError(detail))}),
    ):
        if stored:
            response = await test_stored_connection(
                TestStoredConnectionRequest(connection_id=str(_CONNECTION_ID), project_id=str(_PROJECT_ID)),
                _fake_user(),
            )
        else:
            response = await test_draft_connection(
                TestDraftConnectionRequest(project_id=str(_PROJECT_ID), connection_type="postgresql", credentials=creds),
                _fake_user(),
            )
    assert response["ok"] is False
    assert "nested-secret" not in response["detail"]
    assert "driver-echo" not in response["detail"]
    assert "host.example" in response["detail"]
    assert "retry later" in response["detail"]
    if "nested-secret" not in detail:
        assert response["detail"] == detail


# ---------------------------------------------------------------------------
# discover-schemas (Bug-10224)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_discover_schemas_returns_the_shared_schema_catalogue():
    from src.api.connection_introspect import (
        DiscoverTablesRequest,
        discover_schemas_via_connection,
    )

    fake_conn = _fake_connection()
    fake_user = _fake_user()
    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)
    expected = {"schemas": ["empty_staging", "public"], "truncated": False}
    body = DiscoverTablesRequest(
        connection_id=str(_CONNECTION_ID), project_id=str(_PROJECT_ID),
    )
    with (
        patch("src.api.connection_introspect.get_tenant_db",
              side_effect=_fake_tenant_db_factory(mock_db)),
        _noop_rbac_patch(),
        patch("shared.source_schema_discovery.discover_schemas",
              new_callable=AsyncMock, return_value=expected) as mock_discover,
    ):
        result = await discover_schemas_via_connection(body=body, current_user=fake_user)

    mock_discover.assert_awaited_once_with(fake_conn, tenant_session=mock_db)
    assert result == expected
