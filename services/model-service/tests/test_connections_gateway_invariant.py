"""Bug-6213: discover/profile endpoints route through the query-router.

These tests verify the gateway-only-data-access invariant: discover_tables,
discover_columns, and profile_tables must call the query-router's
connection-introspect endpoints via HTTP, never opening a direct connection
to the customer's source database from the model-service.

Test strategy:
- Mock the HTTP call to the query-router and assert it is invoked with the
  correct endpoint/body.
- Check that model-service does not call source introspection directly and
  that the profile response carries statistics produced by the routed profiler.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
import types
from unittest.mock import DEFAULT, AsyncMock, MagicMock, patch
from shared.tests.scoped_records import scoped_scalar
from uuid import uuid4

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_PROJECT_ID = uuid4()
_CONNECTION_ID = uuid4()
_TENANT = "test-tenant"
_BEARER = "test-bearer-token"


def _fake_connection(project_id=_PROJECT_ID, connection_type="postgresql"):
    """Return a minimal mock ProjectConnection."""
    conn = MagicMock()
    conn.id = _CONNECTION_ID
    conn.project_id = project_id
    conn.connection_type = connection_type
    conn.encrypted_credentials = b"encrypted"
    conn.config = {}
    return conn


def _fake_user(tenant_id=_TENANT):
    user = MagicMock()
    user.tenant_id = tenant_id
    user.email = "admin@test.local"
    return user


class _FakeRequest:
    """Minimal Request stand-in that carries an Authorization header."""

    def __init__(self, bearer: str = _BEARER):
        self.headers = {"authorization": f"Bearer {bearer}"}
        self.cookies = {}


# ---------------------------------------------------------------------------
# Test: discover_tables routes through the query-router
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_discover_tables_calls_query_router_not_source_introspection():
    """discover_tables must POST to the query-router's
    /introspect/connection/discover-tables endpoint and must NOT import or
    call shared.source_introspection.discover_tables."""
    from src.api.connections import discover_tables

    fake_conn = _fake_connection()
    fake_user = _fake_user()
    fake_request = _FakeRequest()

    # Mock the tenant DB session + connection lookup.
    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)
    mock_db.scalar = AsyncMock(side_effect=scoped_scalar(mock_db, default=DEFAULT), return_value=None)

    expected_tables = [
        {"schema": "public", "table": "orders", "type": "BASE TABLE"},
    ]
    expected_payload = {"tables": expected_tables, "truncated": False}

    async def _fake_tenant_db(tenant_id):
        yield mock_db

    with (
        patch(
            "src.api.connections.get_tenant_db", side_effect=_fake_tenant_db,
        ),
        patch(
            "src.api.connections.forbid_embed_user",
            return_value=fake_user,
        ),
        patch(
            "src.api.connections._connection_introspect_via_router",
            new_callable=AsyncMock,
            return_value=expected_payload,
        ) as mock_router_call,
        patch(
            "shared.source_introspection.discover_tables",
            new_callable=AsyncMock,
        ) as mock_direct,
    ):
        result = await discover_tables(
            request=fake_request,
            project_id=_PROJECT_ID,
            connection_id=_CONNECTION_ID,
            schema_filter="sales", table_filter="zz_orders",
            current_user=fake_user,
        )

    # The query-router path was called.
    mock_router_call.assert_awaited_once()
    call_args = mock_router_call.call_args
    assert call_args[0][0] == "discover-tables"
    body = call_args[0][1]
    assert (body["schema_filter"], body["table_filter"]) == ("sales", "zz_orders")
    assert body["connection_id"] == str(_CONNECTION_ID)
    assert body["project_id"] == str(_PROJECT_ID)

    # The direct source_introspection path was NOT called.
    mock_direct.assert_not_awaited()

    # The result is the query-router response (structured truncation payload).
    assert result == expected_payload


# ---------------------------------------------------------------------------
# Test: discover_columns routes through the query-router
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_discover_columns_calls_query_router_not_source_introspection():
    """discover_columns must POST to the query-router's
    /introspect/connection/discover-columns endpoint."""
    from src.api.connections import discover_columns

    fake_conn = _fake_connection()
    fake_user = _fake_user()
    fake_request = _FakeRequest()

    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)
    mock_db.scalar = AsyncMock(side_effect=scoped_scalar(mock_db, default=DEFAULT), return_value=None)

    expected_columns = [
        {"column_name": "id", "data_type": "integer", "is_nullable": False},
    ]

    async def _fake_tenant_db(tenant_id):
        yield mock_db

    with (
        patch(
            "src.api.connections.get_tenant_db", side_effect=_fake_tenant_db,
        ),
        patch(
            "src.api.connections.forbid_embed_user",
            return_value=fake_user,
        ),
        patch(
            "src.api.connections._connection_introspect_via_router",
            new_callable=AsyncMock,
            return_value=expected_columns,
        ) as mock_router_call,
        patch(
            "shared.source_introspection.discover_columns",
            new_callable=AsyncMock,
        ) as mock_direct,
    ):
        result = await discover_columns(
            request=fake_request,
            project_id=_PROJECT_ID,
            connection_id=_CONNECTION_ID,
            schema="public",
            table="orders",
            current_user=fake_user,
        )

    mock_router_call.assert_awaited_once()
    call_args = mock_router_call.call_args
    assert call_args[0][0] == "discover-columns"
    body = call_args[0][1]
    assert body["connection_id"] == str(_CONNECTION_ID)
    assert body["schema"] == "public"
    assert body["table"] == "orders"

    mock_direct.assert_not_awaited()
    assert result == expected_columns


# ---------------------------------------------------------------------------
# Test: profile_tables routes through the query-router
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("row_count,row_count_str", [
    (100_000, None),
    # Bug-11514: above 2**53 the exact count also travels as a string.
    (9_007_199_254_740_993, "9007199254740993"),
])
async def test_profile_tables_calls_query_router_not_source_introspection(
    row_count, row_count_str,
):
    """profile_tables must POST to the query-router's
    /introspect/connection/profile endpoint; classification and role
    suggestion logic runs locally in the model-service."""
    from src.api.connections import profile_tables
    from shared.schemas.pydantic_models import ProfileTablesRequest

    fake_conn = _fake_connection()
    fake_user = _fake_user()
    fake_request = _FakeRequest()

    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)
    mock_db.scalar = AsyncMock(side_effect=scoped_scalar(mock_db, default=DEFAULT), return_value=None)

    # Raw profile data that the query-router would return.
    raw_profile = [
        {
            "schema": "public",
            "table": "orders",
            "columns": [
                {
                    "column_name": "order_id",
                    "data_type": "bigint",
                    "is_nullable": False,
                    "approx_distinct": row_count,
                },
                {
                    "column_name": "amount",
                    "data_type": "numeric",
                    "is_nullable": True,
                    "approx_distinct": 80_000,
                },
                {
                    "column_name": "order_date",
                    "data_type": "timestamp",
                    "is_nullable": False,
                    "approx_distinct": 365,
                },
                {
                    "column_name": "details",
                    "data_type": "record",
                    "is_nullable": True,
                    "approx_distinct": None,
                    "cardinality_skip_reason": "Source type does not support distinct counts.",
                },
            ],
            "row_count": row_count,
        },
    ]

    async def _fake_tenant_db(tenant_id):
        yield mock_db

    body = ProfileTablesRequest(
        tables=[{"schema": "public", "table": "orders"}],
    )

    with (
        patch(
            "src.api.connections.get_tenant_db", side_effect=_fake_tenant_db,
        ),
        patch(
            "src.api.connections.forbid_embed_user",
            return_value=fake_user,
        ),
        patch(
            "src.api.connections._connection_introspect_via_router",
            new_callable=AsyncMock,
            return_value=raw_profile,
        ) as mock_router_call,
        patch(
            "shared.source_introspection.profile_table",
            new_callable=AsyncMock,
        ) as mock_direct,
    ):
        result = await profile_tables(
            request=fake_request,
            project_id=_PROJECT_ID,
            connection_id=_CONNECTION_ID,
            body=body,
            current_user=fake_user,
        )

    # The query-router path was called with the profile endpoint.
    mock_router_call.assert_awaited_once()
    call_args = mock_router_call.call_args
    assert call_args[0][0] == "profile"
    body_sent = call_args[0][1]
    assert body_sent["connection_id"] == str(_CONNECTION_ID)
    assert len(body_sent["tables"]) == 1
    assert body_sent["tables"][0]["table"] == "orders"

    # The direct source_introspection path was NOT called.
    mock_direct.assert_not_awaited()

    # The result contains classification (applied locally).
    assert len(result) == 1
    assert result[0]["table"] == "orders"
    assert result[0]["classification"] == "fact"
    assert result[0]["row_count"] == row_count
    assert result[0]["row_count_str"] == row_count_str
    assert result[0]["columns"][0]["approx_distinct_str"] == row_count_str
    assert result[0]["columns"][1]["approx_distinct_str"] is None
    # Role suggestions are applied.
    cols = result[0]["columns"]
    assert any(c["suggested_role"] == "time_dimension" for c in cols)
    assert result[0]["cardinality_available"] is False
    assert cols[0]["approx_distinct"] == row_count
    assert cols[0]["cardinality_ratio"] == 1
    assert cols[3]["approx_distinct"] is cols[3]["cardinality_ratio"] is None
    assert cols[3]["cardinality_skip_reason"] == "Source type does not support distinct counts."


@pytest.mark.parametrize("connector,unsupported_types,diagnostic,rows_added_during_recovery", [
    ("sqlserver", {"embedding": "VECTOR"}, None, False),
    ("sqlserver", {"embedding": "VARBINARY"}, "42213", False),
    ("sqlserver", {"embedding": "VARBINARY"}, "42213", True),
    ("sqlserver", {"embedding": "VARBINARY"}, "99999", False),
    ("databricks", {
        "labels": "MAP",
        "properties": "ARRAY<MAP<STRING, INT>>",
        "payload": "VARIANT",
        "payloads": "ARRAY<VARIANT>",
    }, None, False),
    ("databricks", {"boundary": "GEOGRAPHY(4326)"}, "unrecognized", False),
    ("snowflake", {"location": "GEOGRAPHY"}, "unrecognized", True),
    ("hadoop_spark", {
        "labels": "MAP<STRING, INT>",
        "properties": "ARRAY<MAP<STRING, INT>>",
        "metadata": "STRUCT<`status`: INT, `attributes`: STRUCT<`scores`: MAP<STRING, INT>>>",
    }, None, False),
    ("redshift", {"shape": "geometry", "location": "geography", "sketch": "HLLSKETCH"}, None, False),
    ("redshift", {"opaque": "EXTENSION_TYPE"}, "XX000", False),
    ("redshift", {"opaque": "EXTENSION_TYPE"}, "42883", True),
])
async def test_profile_api_reports_reliable_statistics_when_columns_cannot_be_counted(
    client, monkeypatch, connector, unsupported_types, diagnostic, rows_added_during_recovery,
):
    from shared import source_executor, source_introspection, source_introspection_databricks, source_pool
    from shared.security.credential_crypto import encrypt_json
    from shared.source_introspection import profile_table
    from .conftest import async_gen_from, make_mock_db

    conn = _fake_connection(connection_type=connector)
    conn.encrypted_credentials = encrypt_json({
        "host": "fixture", "catalog": "main", "port": 5439, "database": "fixture",
    })
    column_types = {"quantity": "INTEGER", **unsupported_types}
    if connector == "hadoop_spark":
        column_types["details"] = "STRUCT<`map<`: INT COMMENT 'map<string, int>'>"
    if rows_added_during_recovery:
        column_types["order_number"] = "INT"
    quantities = [1, 1, 2, None]
    probes = []

    def aggregate_row(sql, opening_quote, closing_quote):
        probes.append(sql)
        if any(f"{opening_quote}{name}{closing_quote}" in sql for name in unsupported_types):
            if connector == "sqlserver":
                raise RuntimeError(
                    "42000",
                    "[42000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]"
                    f"The data type cannot be compared. ({diagnostic}) (SQLExecDirectW)",
                )
            if connector == "redshift":
                from asyncpg import PostgresError

                error = PostgresError("The source cannot compare this data type")
                error.sqlstate = diagnostic or "XX000"
                raise error
            raise RuntimeError("The source rejected a distinct-count expression")
        row_count = len(quantities)
        if f"{opening_quote}quantity{closing_quote}" in sql:
            distinct = len({value for value in quantities if value is not None})
            if rows_added_during_recovery:
                quantities.append(3)
            if f"{opening_quote}details{closing_quote}" in sql:
                return row_count, distinct, 1
            return row_count, distinct
        if rows_added_during_recovery and f"{opening_quote}order_number{closing_quote}" in sql:
            return row_count, row_count
        return (row_count,)

    if connector == "sqlserver":
        async def connect(_dsn):
            cursor = AsyncMock()

            async def execute(sql, *_args):
                if "COLUMN_NAME, DATA_TYPE" in sql:
                    cursor.fetchall.return_value = [
                        (name, dtype, "YES", None, None) for name, dtype in column_types.items()
                    ]
                elif "COUNT_BIG(" in sql.upper():
                    cursor.fetchone.return_value = aggregate_row(sql, "[", "]")

            cursor.execute.side_effect = execute
            cursor.fetchall.return_value = []
            connection = AsyncMock()
            connection.cursor.return_value = cursor
            return connection

        monkeypatch.setattr(source_executor, "_connect_sqlserver", connect)
    elif connector == "redshift":
        async def fetch(sql, *_parameters):
            if sql == 'SHOW COLUMNS FROM TABLE "public"."orders"':
                return [
                    {"column_name": name, "data_type": dtype, "is_nullable": "YES",
                     "numeric_precision": None, "numeric_scale": None}
                    for name, dtype in column_types.items()
                ]
            if sql.startswith("SELECT COUNT("):
                return [aggregate_row(sql, '"', '"')]
            assert sql.startswith("SHOW CONSTRAINTS") or "FROM svv_columns" in sql, sql
            return []

        @asynccontextmanager
        async def acquire(*_args, **_kwargs):
            yield types.SimpleNamespace(fetch=fetch)

        monkeypatch.setattr(source_pool, "acquire_source_connection", acquire)
    elif connector == "snowflake":
        def execute(sql, *_args, **_kwargs):
            if sql == (
                "SELECT column_name, data_type, is_nullable, numeric_precision, numeric_scale "
                "FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE table_schema = ? AND table_name = ? "
                "ORDER BY ordinal_position"
            ):
                cursor.fetchall.return_value = [
                    (name, dtype, "YES", None, None) for name, dtype in column_types.items()
                ]
            elif "COUNT(" in sql.upper():
                cursor.fetchone.return_value = aggregate_row(sql, '"', '"')

        cursor = MagicMock()
        cursor.execute.side_effect = execute
        connection = MagicMock()
        connection.cursor.return_value = cursor
        monkeypatch.setattr(source_introspection, "_open_snowflake", lambda *_args, **_kwargs: connection)
    else:
        def column_metadata():
            for position, (name, dtype) in enumerate(column_types.items(), start=1):
                fields = {
                    "TABLE_CAT": "main", "TABLE_SCHEM": "public", "TABLE_NAME": "orders",
                    "COLUMN_NAME": name, "TYPE_NAME": dtype, "NULLABLE": 1,
                    "ORDINAL_POSITION": position,
                }
                yield types.SimpleNamespace(asDict=fields.copy)

        def execute(sql):
            if "COUNT(" in sql.upper():
                cursor.fetchone.return_value = aggregate_row(sql, "`", "`")
            elif sql.startswith("SHOW FUNCTIONS"):
                cursor.fetchall.return_value = []
            elif "collation(" in sql:
                cursor.fetchone.return_value = ("UTF8_BINARY",)
            else:
                cursor.fetchone.return_value = ('{"columns": []}',)

        cursor = MagicMock()
        cursor.execute.side_effect = execute
        connection = MagicMock()
        connection.cursor.return_value = cursor
        if connector == "hadoop_spark":
            from TCLIService.ttypes import TStatusCode

            connection.client.GetColumns.return_value.status.statusCode = TStatusCode.SUCCESS_STATUS
            cursor.fetchall.return_value = [
                (None, "public", "orders", name, None, dtype, None, None, None, None, 1)
                for name, dtype in column_types.items()
            ]
            monkeypatch.setattr("shared.spark_session.StoppableSparkConnection", lambda **_kwargs: connection)
        else:
            cursor.fetchall.side_effect = lambda: list(column_metadata())
            monkeypatch.setattr(
                source_introspection_databricks, "_databricks_connect_with_credentials",
                lambda _creds, _config: connection,
            )

    db = make_mock_db()
    db.get.return_value = conn

    async def profile_in_router(_path, body, _bearer, **_options):
        profiles = []
        for table in body["tables"]:
            columns, row_count = await profile_table(conn, **table, tenant_session=db)
            profiles.append({**table, "columns": columns, "row_count": row_count})
        return profiles

    monkeypatch.setattr("src.api.connections.get_tenant_db", async_gen_from(db))
    monkeypatch.setattr("src.api.connections._connection_introspect_via_router", profile_in_router)
    response = await client.post(
        f"/api/v1/projects/{_PROJECT_ID}/connections/{_CONNECTION_ID}/profile",
        headers={"Authorization": f"Bearer {_BEARER}"},
        json={"tables": [{"schema": "public", "table": "orders"}]},
    )

    assert response.status_code == 200, response.text
    profile, = response.json()
    assert profile["row_count"] == 4
    columns = {column["column_name"]: column for column in profile["columns"]}
    unavailable = "Source could not compute a distinct count."
    assert columns["quantity"]["approx_distinct"] == 2
    assert columns["quantity"]["cardinality_ratio"] == 0.5
    assert columns["quantity"].get("cardinality_skip_reason") is None
    if connector == "hadoop_spark":
        assert columns["details"]["approx_distinct"] == 1
    for name in unsupported_types:
        assert columns[name]["approx_distinct"] is columns[name]["cardinality_ratio"] is None
        reason = (
            unavailable if diagnostic in {"99999", "XX000", "unrecognized"}
            else "Source type does not support distinct counts."
        )
        assert columns[name]["cardinality_skip_reason"] == reason
    if rows_added_during_recovery:
        assert columns["order_number"]["approx_distinct"] is columns["order_number"]["cardinality_ratio"] is None
        assert columns["order_number"]["cardinality_skip_reason"] == unavailable
        assert len(quantities) == 5
    if diagnostic is None:
        # Known unsupported types are filtered before the single aggregate scan.
        assert len(probes) == 1
    elif connector == "sqlserver" and diagnostic == "42213":
        assert len(probes) == (5 if rows_added_during_recovery else 3)
    elif diagnostic in {"99999", "unrecognized"}:
        # One row-only probe precedes isolation and each rejected half gets smaller.
        assert "DISTINCT" not in probes[1].upper()
        assert len(probes) == (6 if rows_added_during_recovery else 4)


@pytest.mark.asyncio
async def test_profile_tables_rejects_oversized_batch(monkeypatch):
    """Bug-6214: a batch larger than PROFILE_MAX_TABLES is rejected at the
    boundary (422) before any source-DB cardinality scan is issued."""
    from fastapi import HTTPException
    from src.api import connections as conn_mod
    from src.api.connections import profile_tables
    from shared.schemas.pydantic_models import ProfileTablesRequest

    monkeypatch.setenv("PROFILE_MAX_TABLES", "2")

    body = ProfileTablesRequest(
        tables=[{"schema": "public", "table": f"t{i}"} for i in range(3)],
    )

    mock_router = AsyncMock()
    with (
        patch.object(conn_mod, "_connection_introspect_via_router", mock_router),
    ):
        with pytest.raises(HTTPException) as exc:
            await profile_tables(
                request=_FakeRequest(),
                project_id=_PROJECT_ID,
                connection_id=_CONNECTION_ID,
                body=body,
                current_user=_fake_user(),
            )

    assert exc.value.status_code == 422
    # The runaway scan was never dispatched.
    mock_router.assert_not_awaited()


# ---------------------------------------------------------------------------
# Test: _connection_introspect_via_router calls the correct URL
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_introspect_via_router_posts_to_query_router_url():
    """_connection_introspect_via_router must POST to the query-router's
    /api/v1/introspect/connection/<path> URL with the bearer token."""
    from src.api.connections import _connection_introspect_via_router

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = [{"schema": "public", "table": "t"}]

    with patch("src.api.connections.httpx.AsyncClient") as MockClient:
        mock_client_instance = AsyncMock()
        mock_client_instance.post = AsyncMock(return_value=mock_response)
        MockClient.return_value.__aenter__ = AsyncMock(
            return_value=mock_client_instance,
        )
        MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

        result = await _connection_introspect_via_router(
            "discover-tables",
            {"connection_id": "abc", "project_id": "xyz"},
            "my-token",
        )

    mock_client_instance.post.assert_awaited_once()
    call_args = mock_client_instance.post.call_args
    url = call_args[0][0]
    assert "/api/v1/introspect/connection/discover-tables" in url
    headers = call_args[1]["headers"]
    assert headers["Authorization"] == "Bearer my-token"


# ---------------------------------------------------------------------------
# Test: discover_tables rejects wrong-project connection
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_discover_tables_rejects_wrong_project():
    """If the connection belongs to a different project, return 404."""
    from fastapi import HTTPException
    from src.api.connections import discover_tables

    other_project = uuid4()
    fake_conn = _fake_connection(project_id=other_project)
    fake_user = _fake_user()
    fake_request = _FakeRequest()

    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)
    mock_db.scalar = AsyncMock(side_effect=scoped_scalar(mock_db, default=DEFAULT), return_value=None)

    async def _fake_tenant_db(tenant_id):
        yield mock_db

    with (
        patch("src.api.connections.get_tenant_db", side_effect=_fake_tenant_db),
        patch("src.api.connections.forbid_embed_user", return_value=fake_user),
        pytest.raises(HTTPException) as exc_info,
    ):
        await discover_tables(
            request=fake_request,
            project_id=_PROJECT_ID,
            connection_id=_CONNECTION_ID,
            schema_filter=None,
            current_user=fake_user,
        )

    assert exc_info.value.status_code == 404


# ---------------------------------------------------------------------------
# Test: /test routes through the query-router (F-014-04)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_test_connection_calls_query_router_not_source_introspection():
    """Stored /test must POST to query-router /introspect/connection/test."""
    from src.api.connections import test_connection

    fake_conn = _fake_connection()
    fake_user = _fake_user()
    fake_request = _FakeRequest()
    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)
    mock_db.scalar = AsyncMock(side_effect=scoped_scalar(mock_db, default=DEFAULT), return_value=None)

    async def _fake_tenant_db(tenant_id):
        yield mock_db

    with (
        patch("src.api.connections.get_tenant_db", side_effect=_fake_tenant_db),
        patch(
            "src.api.connections._connection_introspect_via_router",
            new_callable=AsyncMock,
            return_value={"ok": True},
        ) as mock_router_call,
        patch(
            "shared.source_introspection.test_connection",
            new_callable=AsyncMock,
        ) as mock_direct,
        patch(
            "shared.source_introspection.test_connection_raw",
            new_callable=AsyncMock,
        ) as mock_raw,
    ):
        result = await test_connection(
            request=fake_request,
            project_id=_PROJECT_ID,
            connection_id=_CONNECTION_ID,
            current_user=fake_user,
        )

    # A passing test also measures the behaviour (constitution 4.17), through
    # the query router as well: both calls stay on the governed path.
    assert [c.args[0] for c in mock_router_call.await_args_list] == ["test", "behaviour"]
    mock_direct.assert_not_awaited()
    mock_raw.assert_not_awaited()
    assert result == {"ok": True, "behaviour": "not_measured"}  # the stand-in router measures nothing


@pytest.mark.asyncio
async def test_test_connection_payload_calls_query_router_not_source_introspection():
    """Draft /test must POST to query-router /introspect/connection/test-draft."""
    from src.api.connections import test_connection_payload
    from shared.schemas.pydantic_models import ConnectionTestRequest

    fake_user = _fake_user()
    fake_request = _FakeRequest()
    body = ConnectionTestRequest(
        connection_type="postgresql",
        credentials={"host": "h", "username": "u", "password": "p"},
    )

    with (
        patch(
            "src.api.connections._connection_introspect_via_router",
            new_callable=AsyncMock,
            return_value={"ok": True},
        ) as mock_router_call,
        patch(
            "shared.source_introspection.test_connection_raw",
            new_callable=AsyncMock,
        ) as mock_raw,
    ):
        result = await test_connection_payload(
            request=fake_request,
            project_id=_PROJECT_ID,
            body=body,
            current_user=fake_user,
        )

    mock_router_call.assert_awaited_once()
    assert mock_router_call.call_args[0][0] == "test-draft"
    mock_raw.assert_not_awaited()
    assert result == {"ok": True}


@pytest.mark.asyncio
async def test_merged_connection_test_uses_the_draft_router_redaction_owner():
    from src.api.connections import test_connection_merged
    from shared.schemas.pydantic_models import ConnectionUpdate
    from shared.security.credential_crypto import encrypt_blob
    import json

    conn = _fake_connection()
    conn.encrypted_credentials = encrypt_blob(json.dumps({
        "host": "stored.example", "password": "stored-secret",
        "options": {"password": "nested-secret"},
    }).encode())
    db = AsyncMock()
    db.get.return_value = conn
    db.scalar = AsyncMock(side_effect=scoped_scalar(db, default=DEFAULT), return_value=None)
    async def sessions(_tenant):
        yield db

    diagnostic = {"ok": False, "detail": "Driver on edited.example refused PWD=***; retry later"}
    with (
        patch("src.api.connections.get_tenant_db", sessions),
        patch("src.api.connections._connection_introspect_via_router", AsyncMock(return_value=diagnostic)) as routed,
        patch("shared.source_introspection.test_connection_raw", new_callable=AsyncMock) as direct,
    ):
        result = await test_connection_merged(
            request=_FakeRequest(), project_id=_PROJECT_ID, connection_id=_CONNECTION_ID,
            body=ConnectionUpdate(credentials={"host": "edited.example", "password": ""}),
            current_user=_fake_user(),
        )
    routed.assert_awaited_once()
    operation, payload, bearer = routed.call_args.args
    assert operation == "test-draft" and bearer == _BEARER
    assert payload["project_id"] == str(_PROJECT_ID)
    assert payload["credentials"] == {
        "host": "edited.example", "password": "stored-secret",
        "options": {"password": "nested-secret"},
    }
    direct.assert_not_awaited()
    assert result == diagnostic
