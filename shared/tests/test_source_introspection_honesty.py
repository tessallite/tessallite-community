"""F-014-05 / F-014-09 / G-014-02: introspection honesty.

Truncation is a flag, never a selectable ``__truncated__`` row. BigQuery
profile SQL uses APPROX_COUNT_DISTINCT and ``__TABLES__``, not COUNT(*).
"""
from __future__ import annotations

import pytest

from tests.sqlserver_fake import AsyncSqlServerConnection

from shared.source_introspection import (
    TRUNCATION_SCHEMA,
    TRUNCATION_TABLE,
    _build_cardinality_sql,
    _bq_tables_row_count_sql,
    is_truncation_marker,
    normalize_discover_payload,
)


@pytest.mark.asyncio
async def test_redshift_column_discovery_uses_first_relation_on_search_path(monkeypatch):
    from types import SimpleNamespace
    from shared import source_introspection as owner

    # The catalog returns matches in an order unrelated to the search path.
    path = "\x1f".join(("pg_catalog", "empty", "sales.west,region", "public"))
    relations = [
        {"schema_name": schema, "table_name": "orders", "search_path": path}
        for schema in ("public", "sales.west,region", "preview")
    ]
    keys = {'"sales.west,region"."orders"': "customer_id", '"public"."orders"': "unrelated_key"}

    async def fetch(_connection_args, sql, *params, connector):
        if "pg_catalog.pg_class" in sql and params == ("orders",):
            # As measured on Redshift Serverless: the array has no cast to text.
            if "current_schemas(true)::" in sql:
                raise RuntimeError("cannot cast type name[] to character varying")
            assert "array_to_string(pg_catalog.current_schemas(true), chr(31))" in sql
            return relations
        ref = sql.removeprefix("SHOW COLUMNS FROM TABLE ")
        return [
            {"column_name": keys[ref], "data_type": "integer", "is_nullable": "NO",
             "numeric_precision": 32, "numeric_scale": 0}
        ] if ref in keys else []

    monkeypatch.setattr(owner, "fetch_introspection_pg", fetch)
    monkeypatch.setattr(owner, "_decrypt", lambda _value: {
        "host": "source", "port": 5439, "database": "sales",
    })
    connection = SimpleNamespace(connection_type="redshift", config={}, encrypted_credentials=b"fixture")
    assert await owner.discover_columns(
        connection, schema=None, table="orders", with_primary_keys=False,
        tenant_session=SimpleNamespace(info={"tenant_id": "metadata-fixture"}),
    ) == [{"column_name": "customer_id", "data_type": "integer", "is_nullable": False}]

    async def session_info(sql):
        if sql.startswith("SHOW"):
            return {"enable_case_sensitive_identifier": "off"}
        return {"namespace_id": "cluster", "database_name": "sales", "schema_name": "empty"}

    async def location(name):
        session = SimpleNamespace(fetch_one=session_info, fetch=lambda *args: fetch(None, *args, connector="redshift"))
        return await owner.postgres_family_table_location(session, "redshift", name)

    assert (await location("orders"))[1] == "sales.sales.west,region.orders"
    relations.pop(1)
    assert await location("orders") == await location("public.ORDERS")
    relations.pop(0)
    with pytest.raises(ValueError, match="search path"):
        await location("orders")


@pytest.mark.asyncio
async def test_partial_calendar_names_follow_session_catalog_and_query_path():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from shared.source_introspection import session_qualified_table

    source = SimpleNamespace(
        fetch_one=AsyncMock(return_value={"catalog": "sales", "schema": "analytics"}),
        fetch_scalar=AsyncMock(side_effect=['["sales.analytics","acct1.other.PUBLIC"]', None, 1]),
    )
    assert await session_qualified_table(source, "databricks", "cal", registered=True) == "sales.analytics.cal"
    assert await session_qualified_table(source, "databricks", "ops.cal", registered=True) == "sales.ops.cal"
    assert await session_qualified_table(source, "snowflake", "cal", registered=True) == "other.PUBLIC.cal"
    assert await session_qualified_table(source, "snowflake", "cal", registered=False) == "sales.analytics.cal"


@pytest.mark.asyncio
async def test_sqlserver_storage_distinguishes_creation_from_reader_resolution():
    from types import SimpleNamespace
    from shared.artifact_target_binding import physical_table_storage_key

    connection = SimpleNamespace(connection_type="sqlserver", config={"host": "source", "schema": "other"})
    schemas = {"[calendar]": "dbo", "[dbo].[calendar]": "dbo", "[other].[calendar]": "other"}

    async def lookup(sql, reference):
        schema = schemas.get(reference)
        return {"database_name": "reports", "default_schema": "finance", "schema_name": schema,
                "table_name": "calendar" if schema else None, "obj_id": 1 if schema else None}

    async def key(name, **kwargs):
        return await physical_table_storage_key(
            connection, name, tenant_session=None, tenant_id="test",
            source_connection=SimpleNamespace(fetch_one=lookup), **kwargs,
        )

    assert await key("calendar") == await key("dbo.calendar") != await key("other.calendar")
    assert (await key("new_calendar", allow_missing=True))[1] == "reports.finance.new_calendar"
    with pytest.raises(ValueError, match="SQL Server"):
        await key("new_calendar")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["_discover_columns_pg", "_profile_pg"])
async def test_discovery_and_profile_keep_decimal_bounds(monkeypatch, path):
    from contextlib import asynccontextmanager

    from shared import source_introspection as owner

    rows = [
        {"column_name": "bounded", "data_type": "numeric", "is_nullable": "YES", "numeric_precision": 10, "numeric_scale": 2},
        {"column_name": "unbounded", "data_type": "numeric", "is_nullable": "YES", "numeric_precision": None, "numeric_scale": None},
        {"column_name": "integer", "data_type": "integer", "is_nullable": "NO", "numeric_precision": 32, "numeric_scale": 0},
        {"column_name": "whole", "data_type": "decimal", "is_nullable": "YES", "numeric_precision": 18, "numeric_scale": 0},
    ]

    class Connection:
        async def fetch(self, sql, *args):
            assert "numeric_precision" in sql and "numeric_scale" in sql
            return rows

    @asynccontextmanager
    async def acquire(*args, **kwargs):
        yield Connection()

    async def endpoint(*args, **kwargs):
        return "owned-source", 5432, "db"

    async def cardinality(*args, **kwargs):
        return 2

    monkeypatch.setattr("shared.source_pool.acquire_source_connection", acquire)
    monkeypatch.setattr(owner, "resolve_source_db_endpoint", endpoint)
    monkeypatch.setattr(owner, "_introspect_scope", lambda *args: "owned")
    monkeypatch.setattr(owner, "_cardinality_pg", cardinality)
    result = await getattr(owner, path)({}, {}, schema="public", table="inputs")
    columns = result[0] if path == "_profile_pg" else result
    assert [c["data_type"] for c in columns] == ["numeric(10,2)", "numeric", "integer", "decimal(18,0)"]
    assert [c["is_nullable"] for c in columns] == [True, True, False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["discover", "profile"])
async def test_bigquery_columns_keep_declared_decimal_bounds(monkeypatch, path):
    from types import SimpleNamespace

    from google.cloud.bigquery import SchemaField

    from shared import source_introspection as owner

    class Client:
        def get_table(self, *_args, **_kwargs):
            return SimpleNamespace(num_rows=1, schema=[
                SchemaField("wide", "BIGNUMERIC"),
                SchemaField("fixed", "BIGNUMERIC", precision=50, scale=12),
                SchemaField("whole", "NUMERIC", precision=18),
            ])

        def close(self):
            pass

    async def rows(*_args, **_kwargs):
        return []

    monkeypatch.setattr(owner, "_open_bq_client", lambda *_args: (Client(), "project"))
    monkeypatch.setattr(owner, "_bq_tables_row_count", rows)
    monkeypatch.setattr(owner, "_bq_profile_rows", rows)
    call = owner._discover_columns_bq if path == "discover" else owner._profile_bq
    result = await call({}, {}, schema="dataset", table="events")
    columns = result if path == "discover" else result[0]
    assert {c["column_name"]: c["data_type"].upper() for c in columns} == {
        "wide": "BIGNUMERIC", "fixed": "BIGNUMERIC(50,12)", "whole": "NUMERIC(18,0)",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["discover", "profile"])
async def test_snowflake_columns_keep_exact_numeric_bounds(monkeypatch, path):
    from shared import source_introspection as owner
    from shared.aggregate_type_mapping import source_numeric_kind
    from shared.type_family import NUMERIC, TEXT, type_family

    rows = [
        ("amount", "NUMBER", "YES", 18, 2),
        ("integer_alias", "NUMBER", "NO", 38, 0),
        ("label", "TEXT", "YES", None, None),
    ]

    class Cursor:
        def execute(self, *_args, **_kwargs):
            pass

        def fetchall(self):
            return rows

        def fetchone(self):
            return None

        def close(self):
            pass

    class Connection:
        def cursor(self):
            return Cursor()

        def close(self):
            pass

    monkeypatch.setattr(owner, "_open_snowflake", lambda *_args, **_kwargs: Connection())
    result = await getattr(owner, f"_{path}_columns_snowflake" if path == "discover" else "_profile_snowflake")(
        {}, {}, schema="PUBLIC", table="INPUTS",
    )
    columns = result if path == "discover" else result[0]
    types = {column["column_name"]: column["data_type"] for column in columns}
    expected = (
        {"amount": "NUMBER(18,2)", "integer_alias": "NUMBER(38,0)", "label": "TEXT"}
        if path == "discover" else
        {"amount": "number(18,2)", "integer_alias": "number(38,0)", "label": "text"}
    )
    assert types == expected
    assert source_numeric_kind(types["amount"], "snowflake") == ("exact", 2)
    assert source_numeric_kind(types["integer_alias"], "snowflake") == ("exact", 0)
    assert type_family(types["integer_alias"]) == NUMERIC
    assert type_family(types["label"]) == TEXT


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["discover", "profile"])
async def test_sqlserver_columns_keep_exact_numeric_bounds(monkeypatch, path):
    import sys
    from types import SimpleNamespace

    from shared import source_introspection as owner
    from shared.aggregate_type_mapping import aggregate_result_type, source_numeric_kind
    from shared.type_family import NUMERIC, TEXT, type_family

    rows = [
        ("amount", "decimal", "YES", 18, 2),
        ("quantity", "numeric", "YES", 12, 3),
        ("price", "money", "YES", 19, 4),
        ("small_price", "smallmoney", "YES", 10, 4),
        ("id", "int", "NO", 10, 0),
        ("wide_approx", "float", "YES", 53, None),
        ("narrow_approx", "real", "YES", 24, None),
        ("flag", "bit", "NO", None, None),
        ("label", "nvarchar", "YES", None, None),
    ]

    class Cursor:
        async def execute(self, *_args, **_kwargs):
            pass

        async def fetchall(self):
            return rows

        async def fetchone(self):
            return None

        async def close(self):
            pass

    async def connect(**_kwargs):
        async def close_connection():
            pass

        return AsyncSqlServerConnection(Cursor(), on_close=close_connection)

    monkeypatch.setitem(sys.modules, "aioodbc", SimpleNamespace(connect=connect))
    result = await getattr(owner, f"_{path}_columns_sqlserver" if path == "discover" else "_profile_sqlserver")(
        {"host": "owned-test"}, {}, schema="dbo", table="inputs",
    )
    columns = result if path == "discover" else result[0]
    types = {column["column_name"]: column["data_type"] for column in columns}
    assert types == {
        "amount": "decimal(18,2)", "quantity": "numeric(12,3)",
        "price": "money", "small_price": "smallmoney",
        "id": "int", "wide_approx": "float", "narrow_approx": "real",
        "flag": "bit", "label": "nvarchar",
    }
    assert source_numeric_kind(types["amount"], "sqlserver") == ("exact", 2)
    assert source_numeric_kind(types["price"], "sqlserver") == ("exact", 4)
    assert source_numeric_kind(types["small_price"], "sqlserver") == ("exact", 4)
    assert aggregate_result_type("sum", "postgresql", source_type=types["price"], source_dialect="sqlserver") == "NUMERIC(38, 4)"
    assert aggregate_result_type("sum", "postgresql", source_type=types["small_price"], source_dialect="sqlserver") == "NUMERIC(38, 4)"
    assert source_numeric_kind(types["id"], "sqlserver") == ("integer", 0)
    assert type_family(types["id"]) == NUMERIC
    assert type_family(types["label"]) == TEXT


@pytest.mark.asyncio
async def test_discovery_cap_sets_a_separate_notice_and_keeps_real_table_names(monkeypatch):
    from contextlib import asynccontextmanager
    from shared import source_introspection as owner

    rows = [{"table_schema": "public", "table_name": "__truncated__", "table_type": "BASE TABLE"}]
    rows += [{"table_schema": "public", "table_name": f"table_{i}", "table_type": "BASE TABLE"} for i in range(500)]
    class Connection:
        async def fetch(self, sql, *args):
            return rows
    @asynccontextmanager
    async def acquire(*args, **kwargs):
        yield Connection()
    async def endpoint(*args, **kwargs):
        return "source", 5432, "db"
    monkeypatch.setattr("shared.source_pool.acquire_source_connection", acquire)
    monkeypatch.setattr(owner, "resolve_source_db_endpoint", endpoint)
    monkeypatch.setattr(owner, "_introspect_scope", lambda *args: "owned")
    payload = normalize_discover_payload(await owner._discover_tables_pg({}, {}, schema="public"))
    assert payload["truncated"] is True
    assert len(payload["tables"]) == 500
    assert payload["tables"][0] == {"schema": "public", "table": "__truncated__", "type": "BASE TABLE"}
    assert all(not is_truncation_marker(row) for row in payload["tables"])


def test_normalize_discover_payload_tuple_sets_truncated_without_sentinel():
    tables = [{"schema": "public", "table": "orders", "type": "BASE TABLE"}]
    payload = normalize_discover_payload((tables, True))
    assert payload["truncated"] is True
    assert payload["tables"] == tables
    assert all(not is_truncation_marker(t) for t in payload["tables"])


def test_normalize_discover_payload_strips_legacy_sentinel_row():
    raw = [
        {"schema": "public", "table": "orders", "type": "BASE TABLE"},
        {"schema": TRUNCATION_SCHEMA, "table": TRUNCATION_TABLE, "type": "NOTICE"},
    ]
    payload = normalize_discover_payload(raw)
    assert payload["truncated"] is True
    assert payload["tables"] == [
        {"schema": "public", "table": "orders", "type": "BASE TABLE"},
    ]


def test_normalize_discover_payload_keeps_real_public_truncated_table_bug_9290():
    """Bug-9290: a PostgreSQL table named ``__truncated__`` in ``public`` is real."""
    row = {"schema": "public", "table": "__truncated__", "type": "BASE TABLE"}
    payload = normalize_discover_payload([row])
    assert payload["truncated"] is False
    assert payload["tables"] == [row]
    assert is_truncation_marker(row) is False


@pytest.mark.asyncio
async def test_profile_table_rejects_truncation_marker():
    from shared.source_introspection import profile_table

    conn = type("C", (), {"connection_type": "postgresql", "encrypted_credentials": b"x", "config": {}})()
    with pytest.raises(ValueError, match="Truncation markers"):
        await profile_table(conn, schema=TRUNCATION_SCHEMA, table=TRUNCATION_TABLE)


@pytest.mark.asyncio
async def test_profile_table_does_not_reject_public_truncated_bug_9290():
    """Bug-9290: profile_table must not raise for a real public.__truncated__ table."""
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, patch

    from shared.source_introspection import profile_table

    conn = type(
        "C",
        (),
        {
            "connection_type": "postgresql",
            "encrypted_credentials": b"x",
            "config": {},
            "project_id": None,
        },
    )()

    async def _fake_profile(*_a, **_k):
        return ([{"column_name": "id", "data_type": "int", "is_nullable": False}], 1)

    @asynccontextmanager
    async def _noop_audit(*_a, **_k):
        yield

    with (
        patch("shared.source_introspection._decrypt", return_value={"host": "h"}),
        patch(
            "shared.source_introspection._PROFILE_DISPATCH",
            {"postgresql": _fake_profile},
        ),
        patch(
            "shared.source_introspection._stamp_primary_keys",
            new_callable=AsyncMock,
            return_value=[{"column_name": "id", "data_type": "int", "is_nullable": False}],
        ),
        patch("shared.source_introspection._audited_introspection", _noop_audit),
    ):
        columns, row_count = await profile_table(
            conn, schema="public", table="__truncated__",
        )
    assert row_count == 1
    assert columns[0]["column_name"] == "id"


def test_normalize_discover_payload_dict_passthrough():
    payload = normalize_discover_payload(
        {"tables": [{"schema": "s", "table": "t", "type": "BASE TABLE"}], "truncated": False}
    )
    assert payload["truncated"] is False
    assert len(payload["tables"]) == 1


def test_bq_profile_sql_is_approx_and_tables_metadata():
    sql, _, leading = _build_cardinality_sql(
        "bigquery", "analytics", "events",
        [{"column_name": "user_id", "data_type": "string", "approx_distinct": None}],
    )
    assert leading is False
    assert "APPROX_COUNT_DISTINCT" in sql
    assert "COUNT(DISTINCT" not in sql
    assert "COUNT(*)" not in sql
    meta = _bq_tables_row_count_sql("proj", "analytics")
    assert "__TABLES__" in meta
    assert "@table_id" in meta


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "fail_at", "operation_raises"),
    [
        ("_test_bq", "list_datasets", True),
        ("_discover_tables_bq", "list_tables", True),
        ("_discover_columns_bq", "get_table", True),
        ("_profile_bq", "get_table", True),
        # Profile query-result errors are intentionally best-effort; the
        # established fallback values remain visible while the client closes.
        ("_profile_bq", "query_result", False),
    ],
)
async def test_bigquery_owned_client_closes_across_introspection_failures(
    monkeypatch, path, fail_at, operation_raises,
):
    """Bug-13065: each BigQuery owner closes on SDK failure without changing fallbacks."""
    import sys
    from types import ModuleType, SimpleNamespace

    from shared import source_introspection as owner

    sdk_error = RuntimeError(f"controlled {fail_at} failure")
    client_state = {"closed": 0, "query_calls": 0}

    class Client:
        def list_datasets(self, **_kwargs):
            if fail_at == "list_datasets":
                raise sdk_error
            return [SimpleNamespace(dataset_id="dataset")]

        def dataset(self, dataset_id, **_kwargs):
            return SimpleNamespace(dataset_id=dataset_id)

        def list_tables(self, *_args, **_kwargs):
            if fail_at == "list_tables":
                raise sdk_error
            return []

        def get_table(self, _table_ref, **_kwargs):
            if fail_at == "get_table":
                raise sdk_error
            return SimpleNamespace(
                schema=[SimpleNamespace(name="name", field_type="STRING", mode="NULLABLE")],
                num_rows=7,
            )

        def query(self, *_args, **_kwargs):
            client_state["query_calls"] += 1
            call = client_state["query_calls"]

            class QueryJob:
                def done(self):
                    return True

                def result(self, **_kwargs):
                    if fail_at == "query_result" and call == 1:
                        raise sdk_error
                    return []

            return QueryJob()

        def close(self):
            client_state["closed"] += 1

    client = Client()

    class ClientFactory:
        @staticmethod
        def from_service_account_info(*_args, **_kwargs):
            return client

    class QueryJobConfig:
        query_parameters = []

    fake_bigquery = ModuleType("google.cloud.bigquery")
    fake_bigquery.Client = ClientFactory
    fake_bigquery.QueryJobConfig = QueryJobConfig
    fake_bigquery.ScalarQueryParameter = lambda *args: args
    fake_cloud = ModuleType("google.cloud")
    fake_cloud.bigquery = fake_bigquery
    fake_google = ModuleType("google")
    fake_google.cloud = fake_cloud
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.cloud", fake_cloud)
    monkeypatch.setitem(sys.modules, "google.cloud.bigquery", fake_bigquery)
    fake_retry = ModuleType("google.cloud.bigquery.retry")
    fake_retry.DEFAULT_RETRY = SimpleNamespace(with_timeout=lambda seconds: SimpleNamespace(timeout=seconds))
    fake_bigquery.retry = fake_retry
    monkeypatch.setitem(sys.modules, "google.cloud.bigquery.retry", fake_retry)
    monkeypatch.setattr(owner, "_open_bq_client", lambda _creds, _config, **_options: (client, "project"))

    async def run_inline(fn):
        return fn()

    monkeypatch.setattr(owner, "_bounded", run_inline)
    monkeypatch.setattr(owner, "_build_cardinality_sql", lambda *_args, **_kwargs: ("SELECT 1", [], False))

    call = getattr(owner, path)
    if path == "_test_bq":
        invoke = call({}, {})
    elif path == "_discover_tables_bq":
        invoke = call({}, {}, schema="dataset")
    else:
        invoke = call({}, {}, schema="dataset", table="events")

    if operation_raises:
        with pytest.raises(RuntimeError) as raised:
            await invoke
        assert raised.value is sdk_error
    else:
        result = await invoke
        assert result == (
            [{
                "column_name": "name",
                "data_type": "string",
                "is_nullable": True,
                "approx_distinct": None,
            }],
            7,
        )
        assert client_state["query_calls"] == 2
    assert client_state["closed"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "fail_at"), [
    ("_test_spark", "cursor"),
    ("_discover_tables_spark", "execute"),
    ("_discover_columns_spark", "fetchall"),
    ("_profile_spark", "GetColumns"),
])
@pytest.mark.parametrize("operation_fails", [False, True])
async def test_spark_owned_session_closes_without_masking_driver_errors(
    monkeypatch, path, fail_at, operation_fails,
):
    """Bug-13075: Spark worker exit always releases its session and preserves values/errors."""
    import sys
    from types import ModuleType, SimpleNamespace
    from TCLIService.ttypes import TStatusCode

    from shared import source_introspection as owner

    operation_error = RuntimeError("controlled Spark driver error")
    close_calls = []

    def maybe_fail(phase):
        if operation_fails and phase == fail_at:
            raise operation_error

    class Cursor:
        _STATE_RUNNING = 1

        def execute(self, _sql):
            maybe_fail("execute")

        def close(self):
            pass

        def fetchall(self):
            maybe_fail("fetchall")
            if path == "_discover_tables_spark":
                return [("owned", "events")]
            return [(None, "owned", "events", "name", None, "STRING", None, None, None, None, 0)]

        def fetchone(self):
            return (7, 3)

    class Connection:
        sessionHandle = object()

        def __init__(self):
            def get_columns(_request):
                maybe_fail("GetColumns")
                return SimpleNamespace(
                    status=SimpleNamespace(statusCode=TStatusCode.SUCCESS_STATUS),
                    operationHandle=SimpleNamespace(hasResultSet=True),
                )
            self.client = SimpleNamespace(GetColumns=get_columns)

        def cursor(self):
            maybe_fail("cursor")
            return Cursor()

        def close(self):
            close_calls.append(True)
            if operation_fails:
                raise OSError("secondary close error")

    monkeypatch.setattr("shared.spark_session.StoppableSparkConnection", lambda **_kwargs: Connection())

    async def defaults(**_kwargs):
        return {"port": 10000, "database": "owned", "auth_mode": "NONE"}

    monkeypatch.setattr(owner, "resolve_spark_thrift_defaults", defaults)
    kwargs = {} if path == "_test_spark" else {"schema": "owned"}
    if path in {"_discover_columns_spark", "_profile_spark"}:
        kwargs["table"] = "events"
    invoke = getattr(owner, path)({"host": "controlled-source"}, {}, **kwargs)

    if operation_fails:
        with pytest.raises(RuntimeError) as raised:
            await invoke
        assert raised.value is operation_error
    else:
        result = await invoke
        column = {"column_name": "name", "data_type": "string", "is_nullable": False}
        expected = {
            "_test_spark": None,
            "_discover_tables_spark": ([{"schema": "owned", "table": "events", "type": "BASE TABLE"}], False),
            "_discover_columns_spark": [column],
            "_profile_spark": ([{**column, "approx_distinct": 3}], 7),
        }
        assert result == expected[path]
    assert close_calls == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [False, True], ids=["known-types", "rejected-probe"])
async def test_spark_profile_preserves_supported_cardinalities(monkeypatch, recover):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from shared import source_introspection as owner

    fields = {"region": "STRING", "label": "STRUCT<variant:STRING>"}
    if recover:
        fields["extension"] = "STRING"
    else:
        fields.update(payload="VARIANT", nested="ARRAY<STRUCT<value:VARIANT>>", tags="ARRAY<MAP<STRING,INT>>")

    class Cursor:
        def execute(self, sql):
            if any(f"`{name}`" in sql for name in ("payload", "nested", "tags", "extension")):
                raise RuntimeError("source rejected distinct count")
            counts = {"region": 3, "label": 2}
            self.result = (7, *(value for name, value in counts.items() if f"`{name}`" in sql))

        def fetchone(self):
            return self.result

        def close(self):
            pass

    async def run(_creds, _defaults, work, _label, **_kwargs):
        return work(SimpleNamespace(cursor=Cursor))

    monkeypatch.setattr(owner, "resolve_spark_thrift_defaults", AsyncMock(return_value={}))
    monkeypatch.setattr(owner, "_run_spark_introspection", run)
    monkeypatch.setattr(owner, "_spark_catalog_columns", lambda *_args: [
        {"column_name": name, "data_type": data_type} for name, data_type in fields.items()
    ])

    columns, row_count = await owner._profile_spark({}, {}, schema="sales", table="orders")
    by_name = {column["column_name"]: column for column in columns}
    assert row_count == 7
    for name, expected in (("region", 3), ("label", 2)):
        assert by_name[name]["approx_distinct"] == expected
        assert "cardinality_skip_reason" not in by_name[name]
    if recover:
        assert by_name["extension"]["approx_distinct"] is None
        assert by_name["extension"]["cardinality_skip_reason"] == "Source could not compute a distinct count."
    else:
        for name in ("payload", "nested", "tags"):
            assert by_name[name]["approx_distinct"] is None
            assert by_name[name]["cardinality_skip_reason"] == "Source type does not support distinct counts."


@pytest.mark.parametrize("schema,table,expected_schema,expected_table,near_schema,near_table,implicit", [
    ("tenant_1", "sales_orders", r"tenant\_1", r"sales\_orders", "tenantA1", "salesXorders", False),
    ("tenant_1", "sales_orders", r"tenant\_1", r"sales\_orders", "tenantA1", "salesXorders", True),
    ("_tenant", "_sales", r"\\_tenant", r"\\_sales", "atenant", "asales", False),
    ("%tenant", "%sales", r"\\%tenant", r"\\%sales", "atenant", "asales", False),
    (r"tenant%west\1", r"sales%2026\q", r"tenant\%west\\1", r"sales\%2026\\q", None, None, False),
])
def test_spark_column_metadata_requests_literal_names_and_filters_near_matches(
    schema, table, expected_schema, expected_table, near_schema, near_table, implicit,
):
    import re
    from types import SimpleNamespace
    from TCLIService.ttypes import TStatusCode
    from shared.source_introspection import _spark_catalog_columns

    class Cursor:
        _STATE_RUNNING = 1

        def execute(self, sql):
            assert sql == "SELECT current_database()"

        def fetchone(self):
            return (schema,)

        def fetchall(self):
            return [
                (None, near_schema or "tenantA1", near_table or "salesXorders", "forbidden", None, "STRING", None, None, None, None, 1),
                (None, schema, table, "allowed", None, "STRING", None, None, None, None, 0),
            ]

        def close(self):
            pass

    def get_columns(request):
        assert request.schemaName == expected_schema
        assert request.tableName == expected_table
        if near_schema is not None:
            # Spark 3.5.7 MetadataOperation.java:103-105, the percent then
            # underscore replaceAll chains used by GetColumns for both names.
            def spark_regex(pattern):
                pattern = re.sub(r"([^\\])%", r"\1.*", pattern)
                pattern = re.sub(r"\\%", "%", pattern)
                pattern = re.sub(r"^%", ".*", pattern)
                pattern = re.sub(r"([^\\])_", r"\1.", pattern)
                pattern = re.sub(r"\\_", "_", pattern)
                return re.sub(r"^_", ".", pattern)

            for pattern, exact, near in (
                (request.schemaName, schema, near_schema),
                (request.tableName, table, near_table),
            ):
                converted = spark_regex(pattern)
                assert re.fullmatch(converted, exact)
                assert re.fullmatch(converted, near) is None
        return SimpleNamespace(
            status=SimpleNamespace(statusCode=TStatusCode.SUCCESS_STATUS),
            operationHandle=object(),
        )

    conn = SimpleNamespace(
        client=SimpleNamespace(GetColumns=get_columns),
        sessionHandle=object(), cursor=Cursor,
    )
    assert _spark_catalog_columns(conn, None if implicit else schema, table) == [
        {"column_name": "allowed", "data_type": "string", "is_nullable": False},
    ]


@pytest.mark.parametrize("operation_fails", [False, True])
def test_owned_client_close_error_does_not_mask_operation_error(operation_fails):
    """Bug-13065, Bug-13075: cleanup preserves the primary failure for either owner."""
    from shared.source_introspection import _introspection_client_lifetime

    operation_error = RuntimeError("SDK operation failed")
    close_error = OSError("client close failed")
    close_calls = []

    class Client:
        def close(self):
            close_calls.append(True)
            raise close_error

    if operation_fails:
        with pytest.raises(RuntimeError) as raised:
            with _introspection_client_lifetime(Client()):
                raise operation_error
        assert raised.value is operation_error
    else:
        with pytest.raises(OSError) as raised:
            with _introspection_client_lifetime(Client()):
                pass
        assert raised.value is close_error
    assert close_calls == [True]


@pytest.mark.asyncio
async def test_databricks_timeout_during_connect_closes_late_handle_without_query(monkeypatch):
    """Bug-12514: a late Databricks session must not start metadata work after timeout."""
    import asyncio
    import threading
    from shared import source_executor, source_introspection as owner, source_introspection_databricks as dbx
    from shared.source_executor import QueryTimeoutError

    loop = asyncio.get_running_loop()
    connect_entered = asyncio.Event()
    release_connect = threading.Event()
    cursor_calls = []
    connection_closed = asyncio.Event()
    heartbeat = 0

    class Connection:
        def cursor(self):
            cursor_calls.append("cursor")

            class Cursor:
                def schemas(self, **_kwargs):
                    cursor_calls.append("schemas")

                def fetchall(self):
                    return []

                def close(self):
                    pass

            return Cursor()

        def close(self):
            loop.call_soon_threadsafe(connection_closed.set)

    connection = Connection()
    captured_stop = []
    real_run = source_executor._run_ddl_bounded

    async def observe_run(fn, label, *, stop=None, cancel=None, timeout_s=None):
        captured_stop.append(stop)
        return await real_run(fn, label, stop=stop, cancel=cancel, timeout_s=timeout_s)

    def delayed_connect(_creds, _config):
        loop.call_soon_threadsafe(connect_entered.set)
        if not release_connect.wait(2):
            raise AssertionError("test did not release delayed Databricks connect")
        return connection

    monkeypatch.setattr(source_executor, "_get_source_timeout", lambda: 0.03)
    monkeypatch.setattr(owner, "_get_source_timeout", lambda: 0.03)
    monkeypatch.setattr(source_executor, "_run_ddl_bounded", observe_run)
    monkeypatch.setattr(dbx, "_databricks_connect_with_credentials", delayed_connect)

    async def beat():
        nonlocal heartbeat
        while not task.done():
            heartbeat += 1
            await asyncio.sleep(0.001)

    task = asyncio.create_task(dbx.schemas_databricks({"catalog": "main"}, {}))
    ticker = asyncio.create_task(beat())
    try:
        await asyncio.wait_for(connect_entered.wait(), 1)
        assert captured_stop and captured_stop[0] is not None

        async def wait_for_stop():
            while not captured_stop[0].is_set():
                await asyncio.sleep(0.001)

        await asyncio.wait_for(wait_for_stop(), 1)
        assert heartbeat > 0
        release_connect.set()
        with pytest.raises(QueryTimeoutError):
            await asyncio.wait_for(task, 1)
        await asyncio.wait_for(connection_closed.wait(), 1)
        assert cursor_calls == []
    finally:
        release_connect.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, ticker, return_exceptions=True)


@pytest.mark.asyncio
async def test_databricks_profile_timeout_does_not_start_soft_count_fallback(monkeypatch):
    """Bug-12514: a timed-out cardinality probe cannot run its COUNT(*) fallback."""
    import asyncio
    import threading
    from shared import source_executor, source_introspection as owner, source_introspection_databricks as dbx
    from shared.source_executor import QueryTimeoutError

    loop = asyncio.get_running_loop()
    cardinality_entered = asyncio.Event()
    release_cardinality = threading.Event()
    connection_closed = asyncio.Event()
    cursor_closed = asyncio.Event()
    statements = []
    heartbeat = 0

    class Cursor:
        def columns(self, **_kwargs):
            pass

        def execute(self, sql):
            statements.append(sql)
            loop.call_soon_threadsafe(cardinality_entered.set)
            if not release_cardinality.wait(2):
                raise AssertionError("test did not release blocked Databricks cardinality")
            raise RuntimeError("native query interrupted by connection close")

        def fetchall(self):
            class Row(dict):
                def asDict(self):
                    return dict(self)

            return [Row({
                "TABLE_CAT": "main", "TABLE_SCHEM": "sales", "TABLE_NAME": "orders",
                "COLUMN_NAME": "region", "TYPE_NAME": "STRING", "NULLABLE": 1, "ORDINAL_POSITION": 1,
            })]

        def fetchone(self):
            return None

        def close(self):
            loop.call_soon_threadsafe(cursor_closed.set)

    cursor = Cursor()

    class Connection:
        def cursor(self):
            return cursor

        def close(self):
            release_cardinality.set()
            loop.call_soon_threadsafe(connection_closed.set)

    monkeypatch.setattr(source_executor, "_get_source_timeout", lambda: 0.03)
    monkeypatch.setattr(owner, "_get_source_timeout", lambda: 0.03)
    monkeypatch.setattr(dbx, "_databricks_connect_with_credentials", lambda _creds, _config: Connection())

    async def beat():
        nonlocal heartbeat
        while not task.done():
            heartbeat += 1
            await asyncio.sleep(0.001)

    task = asyncio.create_task(
        dbx.profile_databricks({"catalog": "main"}, {}, schema="sales", table="orders")
    )
    ticker = asyncio.create_task(beat())
    try:
        await asyncio.wait_for(cardinality_entered.wait(), 1)
        await asyncio.sleep(0.005)
        assert heartbeat > 0
        with pytest.raises(QueryTimeoutError):
            await asyncio.wait_for(task, 1)
        await asyncio.wait_for(connection_closed.wait(), 1)
        await asyncio.wait_for(cursor_closed.wait(), 1)
        assert len(statements) == 1
        assert "APPROX_COUNT_DISTINCT" in statements[0].upper()
        assert "SELECT COUNT(*) FROM" not in statements[0].upper()
    finally:
        release_cardinality.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, ticker, return_exceptions=True)


@pytest.mark.asyncio
async def test_connection_test_maps_databricks_query_timeout_without_internal_details(monkeypatch):
    """Bug-12514: Test Connection reports a safe timeout message for executor timeouts."""
    from shared import source_introspection as owner
    from shared.source_executor import QueryTimeoutError

    async def timed_out(_creds, _config):
        raise QueryTimeoutError("remote_cancellation=requested; secret=dont-display")

    monkeypatch.setitem(owner._TEST_DISPATCH, "databricks", timed_out)
    monkeypatch.setattr(owner, "_get_source_timeout", lambda: 7)

    ok, detail = await owner.test_connection_raw("databricks", {}, {})
    assert ok is False
    assert detail == (
        "Connection test timed out after 7s — the host may be unreachable or blocked by a firewall."
    )
    assert "dont-display" not in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["timeout", "cancel"])
@pytest.mark.parametrize("phase", ["connect", "cardinality", "discover_tables", "pk_columns", "discover_schemas"])
async def test_sqlserver_profile_retains_interrupted_work_and_closes_handles(
    monkeypatch, phase, interruption,
):
    """A queued close cannot own the introspection request's lifetime."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    import sys
    import threading
    from types import SimpleNamespace

    from shared import source_executor, source_introspection as owner, source_schema_discovery

    loop = asyncio.get_running_loop()
    deadline = 5
    clock_offset = 0
    real_time = loop.time
    if interruption == "timeout":
        monkeypatch.setattr(loop, "time", lambda: real_time() + clock_offset)
    serial = ThreadPoolExecutor(max_workers=1)
    entered, cleaning, close_queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release, cancelled = threading.Event(), threading.Event()
    calls, order = [], []

    def cancel():
        order.append("cancel")
        cancelled.set()
        release.set()

    def block_native():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(2), "test cleanup did not release the native worker"

    async def execute(sql, *args):
        calls.append((sql, args))
        def native_execute():
            should_block = (
                (phase == "cardinality" and len(calls) == 2)
                or (phase in ("discover_tables", "pk_columns", "discover_schemas") and len(calls) == 1)
            )
            if should_block:
                block_native()
                order.append("worker_finished")
                raise RuntimeError("native statement interrupted")
        await loop.run_in_executor(serial, native_execute)

    async def fetchall():
        return [("category", "NVARCHAR", "YES", None, None)]

    async def close_cursor():
        close_queued.set()
        await loop.run_in_executor(serial, lambda: order.append("cursor_closed"))

    async def close_connection():
        close_queued.set()
        await loop.run_in_executor(serial, lambda: order.append("connection_closed"))

    cursor = SimpleNamespace(
        execute=execute, fetchall=fetchall, close=close_cursor,
        _impl=SimpleNamespace(cancel=cancel),
    )
    connection = AsyncSqlServerConnection(cursor, on_close=close_connection)
    async def connect(**kwargs):
        def native_connect():
            if phase == "connect":
                block_native()
                order.append("handle_published")
            return connection
        return await loop.run_in_executor(serial, native_connect)

    # Observe entry to the real retained teardown without replacing its work.
    real_finish = source_executor._finish_source_cleanup
    async def finish(*args, **kwargs):
        cleaning.set()
        return await real_finish(*args, **kwargs)
    monkeypatch.setattr(source_executor, "_finish_source_cleanup", finish)
    monkeypatch.setitem(sys.modules, "aioodbc", SimpleNamespace(connect=connect))
    monkeypatch.setattr(owner, "_get_source_timeout", lambda: deadline)
    if phase == "discover_tables":
        coro = owner._discover_tables_sqlserver({"host": "owned-test"}, {}, schema="s")
    elif phase == "pk_columns":
        coro = owner._pk_columns_sqlserver({"host": "owned-test"}, {}, schema="s", table="t")
    elif phase == "discover_schemas":
        coro = source_schema_discovery._schemas_sqlserver({"host": "owned-test"}, {})
    else:
        coro = owner._profile_sqlserver({"host": "owned-test"}, {}, schema="s", table="t")
    task = asyncio.create_task(coro)
    clean_waiter = asyncio.create_task(cleaning.wait())
    close_waiter = asyncio.create_task(close_queued.wait())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if interruption == "cancel":
            task.cancel()
        else:
            # Expire the real deadline after the worker has entered the driver.
            clock_offset = deadline + 1
        done, _ = await asyncio.wait(
            {task, clean_waiter, close_waiter}, timeout=1,
            return_when=asyncio.FIRST_COMPLETED,
        )
        assert clean_waiter in done, "introspection abandoned work or queued close before cancellation"
        if phase == "connect":
            assert not task.done(), "a late native handle must retain an owner"
            release.set()
        expected = (TimeoutError, source_executor.QueryTimeoutError) if interruption == "timeout" else asyncio.CancelledError
        with pytest.raises(expected):
            await asyncio.wait_for(asyncio.shield(task), 1)
        if phase != "connect":
            assert cancelled.is_set()
            assert order == ["cancel", "worker_finished", "cursor_closed", "connection_closed"]
            assert len(calls) == (2 if phase == "cardinality" else 1), "interruption must not start a fallback count"
        else:
            assert order == ["handle_published", "connection_closed"]
            assert calls == []
    finally:
        release.set()
        for waiter in (clean_waiter, close_waiter):
            waiter.cancel()
        await asyncio.gather(task, clean_waiter, close_waiter, return_exceptions=True)
        serial.shutdown(wait=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cardinality", "fallback", "unavailable"])
async def test_sqlserver_profile_preserves_statistics_and_ordinary_error_fallback(
    monkeypatch, mode,
):
    from types import SimpleNamespace
    import sys

    from shared import source_introspection as owner

    large_row_count = 9_007_199_254_740_993
    large_distinct = 3_000_000_000
    calls, closed = [], []
    unsupported = ("text", "ntext", "image", "xml", "geometry", "geography")
    async def execute(sql, *args):
        calls.append((sql, args))
        if len(calls) >= 2 and "COUNT(" in sql.upper():
            raise RuntimeError(
                "Arithmetic overflow error converting expression to data type int."
            )
        if len(calls) == 2 and (
            mode != "cardinality" or any(f"[input_{dtype}]" in sql for dtype in unsupported)
        ):
            raise RuntimeError("distinct count unavailable")
        if len(calls) == 3 and mode == "unavailable":
            raise RuntimeError("fallback count unavailable")
    async def fetchall():
        return [
            ("category", "NVARCHAR", "YES", None, None),
            *((f"input_{dtype}", dtype.upper(), "YES", None, None) for dtype in unsupported),
        ]
    async def fetchone():
        return (
            (large_row_count, large_distinct)
            if mode == "cardinality"
            else (large_row_count,)
        )
    async def close_cursor():
        closed.append("cursor")
    cursor = SimpleNamespace(execute=execute, fetchall=fetchall, fetchone=fetchone, close=close_cursor)
    async def close_connection():
        closed.append("connection")
    async def connect(**kwargs):
        return AsyncSqlServerConnection(cursor, on_close=close_connection)
    monkeypatch.setitem(sys.modules, "aioodbc", SimpleNamespace(connect=connect))
    columns, count = await owner._profile_sqlserver({"host": "owned-test"}, {}, schema="s", table="t")
    expected_category = {
        "column_name": "category",
        "data_type": "nvarchar",
        "is_nullable": True,
        "approx_distinct": large_distinct if mode == "cardinality" else None,
    }
    if mode != "cardinality":
        expected_category["cardinality_skip_reason"] = "Source could not compute a distinct count."
    assert columns[0] == expected_category
    assert {col["data_type"] for col in columns[1:]} == set(unsupported)
    assert all(col["approx_distinct"] is None and col["cardinality_skip_reason"] for col in columns[1:])
    assert count == (None if mode == "unavailable" else large_row_count)
    assert calls[0][1] == (("s", "t"),)
    assert len(calls) == (2 if mode == "cardinality" else 3)
    # SQL Server COUNT is INT; every count must be emitted as COUNT_BIG.
    assert "COUNT_BIG(*)" in calls[1][0].upper()
    assert "COUNT_BIG(DISTINCT" in calls[1][0].upper()
    if len(calls) == 3:
        assert "COUNT_BIG(*)" in calls[2][0].upper()
    assert closed == ["cursor", "connection"]


@pytest.mark.asyncio
async def test_collation_discovery_distinguishes_default_from_unknown(monkeypatch):
    from shared import source_introspection as owner

    async def discover(*_args, **_kwargs):
        return {"name": "__database_default__"}

    monkeypatch.setitem(owner._OWN_COLLATION_DISPATCH, "postgresql", discover)
    stamped = await owner._stamp_collations(
        [{"column_name": "name"}, {"column_name": "missing"}],
        connector="postgresql", creds={}, config={}, schema="public", table="t",
    )
    assert stamped == [
        {"column_name": "name", "source_collation": "__database_default__"},
        {"column_name": "missing", "source_collation": "__unknown__"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("connector", ["hadoop_spark"])
async def test_unsupported_collation_discovery_is_explicitly_unknown(connector):
    from shared.source_introspection import _stamp_collations

    stamped = await _stamp_collations(
        [{"column_name": "name"}], connector=connector, creds={}, config={}, schema="s", table="t",
    )
    assert stamped == [{"column_name": "name", "source_collation": "__unknown__"}]


@pytest.mark.asyncio
async def test_bigquery_collation_discovery_uses_effective_field_metadata(monkeypatch):
    from types import SimpleNamespace
    from shared import source_introspection as owner

    class Field:
        def __init__(self, name, collation=None, *, mode="NULLABLE", fields=()):
            self.name = name
            self.collation = collation
            self.mode = mode
            self.fields = fields

        def to_api_repr(self):
            return {"collation": self.collation} if self.collation else {}

    class Client:
        def __init__(self):
            self.closed = False
            self.fail = False

        def get_table(self, table_ref, **_kwargs):
            assert table_ref == "source_project.dataset.members"
            if self.fail:
                raise ConnectionError("catalogue unavailable")
            return SimpleNamespace(schema=[
                Field("plain"), Field("own", "und:ci"),
                Field("repeated", mode="REPEATED"),
                Field("nested", fields=(Field("child", "und:ci"),)),
            ])

        def close(self):
            self.closed = True

    clients = []

    def open_client(_creds, _config):
        client = Client()
        client.fail = bool(clients)
        clients.append(client)
        return client, "source_project"

    monkeypatch.setattr(owner, "_open_bq_client", open_client)
    stamped = await owner._stamp_collations(
        [{"column_name": "plain"}, {"column_name": "own"},
         {"column_name": "repeated"}, {"column_name": "nested"},
         {"column_name": "missing"}],
        connector="bigquery", creds={}, config={}, schema="dataset", table="members",
    )
    assert stamped == [
        {"column_name": "plain", "source_collation": "__database_default__"},
        {"column_name": "own", "source_collation": "und:ci"},
        {"column_name": "repeated", "source_collation": "__unknown__"},
        {"column_name": "nested", "source_collation": "__unknown__"},
        {"column_name": "missing", "source_collation": "__unknown__"},
    ]
    assert clients[0].closed

    failed = await owner._stamp_collations(
        [{"column_name": "plain", "source_collation": "__database_default__"}],
        connector="bigquery", creds={}, config={}, schema="dataset", table="members",
    )
    assert failed == [{"column_name": "plain", "source_collation": "__unknown__"}]
    assert clients[1].closed


@pytest.mark.asyncio
async def test_snowflake_collation_discovery_uses_described_column_type(monkeypatch):
    from shared import source_introspection as owner

    class Cursor:
        def __init__(self, fail):
            self.fail = fail
            self.closed = False

        def execute(self, sql, **_kwargs):
            assert sql == 'DESCRIBE TABLE "SOURCE_DB"."SCRATCH"."MEMBERS"'
            if self.fail:
                raise ConnectionError("catalogue unavailable")

        def fetchall(self):
            return [
                ("PLAIN", "VARCHAR(16777216)", "COLUMN"),
                ("OWN", "VARCHAR(16777216) COLLATE 'en-ci'", "COLUMN"),
                ("EMPTY", "VARCHAR(16777216) COLLATE ''", "COLUMN"),
                ("STRUCTURED", "ARRAY(VARCHAR)", "COLUMN"),
                ("MALFORMED", "VARCHAR COLLATE unknown", "COLUMN"),
            ]

        def close(self):
            self.closed = True

    class Connection:
        def __init__(self, fail):
            self.cursor_obj = Cursor(fail)
            self.closed = False

        def cursor(self):
            return self.cursor_obj

        def close(self):
            self.closed = True

    connections = []

    def open_connection(*_args, **_kwargs):
        conn = Connection(bool(connections))
        connections.append(conn)
        return conn

    monkeypatch.setattr(owner, "_open_snowflake", open_connection)
    columns = [{"column_name": name} for name in
               ("PLAIN", "OWN", "EMPTY", "STRUCTURED", "MALFORMED", "MISSING")]
    stamped = await owner._stamp_collations(
        columns, connector="snowflake", creds={}, config={},
        catalog="SOURCE_DB", schema="SCRATCH", table="MEMBERS",
    )
    assert [column["source_collation"] for column in stamped] == [
        "__database_default__", "en-ci", "__database_default__",
        "__unknown__", "__unknown__", "__unknown__",
    ]
    assert connections[0].cursor_obj.closed and connections[0].closed

    failed = await owner._stamp_collations(
        [{"column_name": "PLAIN", "source_collation": "__database_default__"}],
        connector="snowflake", creds={}, config={},
        catalog="SOURCE_DB", schema="SCRATCH", table="MEMBERS",
    )
    assert failed == [{"column_name": "PLAIN", "source_collation": "__unknown__"}]
    assert connections[1].cursor_obj.closed and connections[1].closed


@pytest.mark.asyncio
async def test_collation_only_discovery_uses_one_catalogue_read_and_no_key_or_type_reads(monkeypatch):
    """Bug-12591: parity reads only collations through the existing owner."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from contextlib import asynccontextmanager
    from shared import source_introspection as owner

    @asynccontextmanager
    async def audit(*args, **kwargs):
        yield

    probe = AsyncMock(return_value={"region": "__database_default__"})
    forbidden = AsyncMock(side_effect=AssertionError("full/key discovery on parity path"))
    monkeypatch.setitem(owner._OWN_COLLATION_DISPATCH, "postgresql", probe)
    monkeypatch.setitem(owner._DISCOVER_COLUMNS_DISPATCH, "postgresql", forbidden)
    monkeypatch.setitem(owner._PK_COLUMNS_DISPATCH, "postgresql", forbidden)
    monkeypatch.setattr(owner, "_audited_introspection", audit)
    monkeypatch.setattr(owner, "_guard_unconfigured", lambda obj: None)
    monkeypatch.setattr(owner, "_decrypt", lambda value: {})
    conn = SimpleNamespace(connection_type="postgresql", encrypted_credentials=b"ciphertext", config={}, project_id="project")
    assert await owner.discover_column_collations(conn, schema="public", table="sales") == {"region": "__database_default__"}
    assert await owner.discover_column_collations(conn, schema="", table="sales") == {}
    assert await owner.discover_column_collations(conn, catalog="other", schema="public", table="sales") == {}
    probe.assert_awaited_once()
    forbidden.assert_not_awaited()
    probe.side_effect = ConnectionError("catalogue unavailable")
    with pytest.raises(ConnectionError):
        await owner.discover_column_collations(conn, schema="public", table="sales")
    # These connectors now have their own collation catalogue paths. Stub the
    # catalogue owner, as above, so the fixture exercises dispatch without a
    # live connector or a column/type/key discovery fallback.
    for connector in ("hadoop_spark", "databricks", "redshift"):
        catalogue = AsyncMock(return_value={})
        monkeypatch.setitem(owner._OWN_COLLATION_DISPATCH, connector, catalogue)
        conn.connection_type = connector
        assert await owner.discover_column_collations(conn, schema="public", table="sales") == {}
        catalogue.assert_awaited_once()
    forbidden.assert_not_awaited()


@pytest.mark.asyncio
async def test_collation_only_discovery_reads_real_postgres_default_and_override():
    """Bug-12591: lightweight proof retains real catalogue collation semantics."""
    import os
    import uuid
    from types import SimpleNamespace
    import asyncpg
    from sqlalchemy.engine import make_url
    from shared.source_introspection import discover_column_collations
    from shared.security.credential_crypto import encrypt_json

    database_url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not database_url:
        pytest.skip("requires the authoritative job's disposable PostgreSQL")
    url = make_url(database_url)
    creds = {"host": url.host, "port": url.port, "database": url.database,
             "user": url.username, "password": url.password}
    connection = await asyncpg.connect(**creds)
    schema = "collation_" + uuid.uuid4().hex
    # Test-created identifiers are UUIDs, never user-provided source references.
    await connection.execute(f'CREATE SCHEMA "{schema}"')
    try:
        await connection.execute(f'CREATE TABLE "{schema}".members (caption text, exact_caption text COLLATE "C")')
        source = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4(), connection_type="postgresql",
                                 encrypted_credentials=encrypt_json(creds), config={})
        rows = await discover_column_collations(
            source, schema=schema, table="members",
            tenant_session=SimpleNamespace(info={"tenant_id": "collation-integration"}),
        )
        assert rows == {"caption": "__database_default__", "exact_caption": "C"}
        # A name without a schema is read where governed queries read it: the connection's schema.
        for config, expected in (({"schema": schema}, rows), ({}, {})):
            source.config = config
            assert await discover_column_collations(
                source, schema=None, table="members",
                tenant_session=SimpleNamespace(info={"tenant_id": "collation-integration"}),
            ) == expected
        assert await discover_column_collations(
            source, schema=schema, table="missing",
            tenant_session=SimpleNamespace(info={"tenant_id": "collation-integration"}),
        ) == {}
    finally:
        await connection.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('connector', ['spark', 'snowflake'])
@pytest.mark.parametrize('phase', ['connect', 'cardinality'])
@pytest.mark.parametrize('interruption', ['timeout', 'cancel'])
async def test_profile_interruption_owns_session_and_never_starts_fallback(
    monkeypatch, connector, phase, interruption,
):
    """Bug-13113: a blocked profile is released by its owner, never abandoned."""
    import asyncio
    import sys
    import threading
    from types import ModuleType, SimpleNamespace
    from TCLIService.ttypes import TStatusCode

    from shared import source_executor, source_introspection as owner

    entered, cleanup_started = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    statements, closed = [], []
    loop = asyncio.get_running_loop()
    real_time = loop.time
    clock_offset = 0.0
    if interruption == 'timeout':
        # Exercise the real deadline after the intended driver stage starts;
        # thread startup and SQL compilation must not consume the test window.
        monkeypatch.setattr(loop, 'time', lambda: real_time() + clock_offset)

    def block():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(2), 'profile owner did not release its blocked driver'

    class Cursor:
        _STATE_RUNNING = 1

        def execute(self, sql, *_args, **kwargs):
            statements.append(sql)
            if connector == 'snowflake':
                assert kwargs['timeout'] > 0
            if len(statements) == (1 if connector == 'spark' else 2):
                block()
                raise RuntimeError('query interrupted by connection close')

        def fetchall(self):
            return [(None, 'owned', 'events', 'region', None, 'STRING', None, None, None, None, 1)]

        def fetchone(self):
            return (7, 3)

        def close(self):
            closed.append('cursor')

    class Connection:
        sessionHandle = object()

        def __init__(self):
            self.client = SimpleNamespace(GetColumns=lambda _request: SimpleNamespace(
                status=SimpleNamespace(statusCode=TStatusCode.SUCCESS_STATUS),
                operationHandle=SimpleNamespace(hasResultSet=True),
            ))

        def cursor(self):
            return Cursor()

        def close(self):
            closed.append('connection')
            release.set()

    def connect(**_kwargs):
        if phase == 'connect':
            block()
        return Connection()

    async def defaults(**_kwargs):
        return {'port': 10000, 'database': 'owned', 'auth_mode': 'NONE'}

    real_finish = source_executor._finish_source_cleanup

    async def finish(*args, **kwargs):
        cleanup_started.set()
        return await real_finish(*args, **kwargs)

    monkeypatch.setattr(source_executor, '_finish_source_cleanup', finish)
    monkeypatch.setattr(owner, '_get_source_timeout', lambda: 30)
    monkeypatch.setattr(owner, 'resolve_spark_thrift_defaults', defaults)
    monkeypatch.setattr('shared.spark_session.StoppableSparkConnection', connect)
    monkeypatch.setattr(owner, '_open_snowflake', lambda *_args, **kwargs: connect(**kwargs))
    task = asyncio.create_task(getattr(owner, f'_profile_{connector}')(
        {'host': 'owned'}, {}, schema='owned', table='events',
    ))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if interruption == 'cancel':
            task.cancel()
        else:
            clock_offset = 31.0
        await asyncio.wait_for(cleanup_started.wait(), 1)
        if phase == 'connect':
            assert not task.done(), 'late connection must retain a cleanup owner'
            release.set()
        expected = owner.QueryTimeoutError if interruption == 'timeout' else asyncio.CancelledError
        with pytest.raises(expected):
            await asyncio.wait_for(asyncio.shield(task), 1)
        assert closed.count('connection') == 1
        assert len(statements) == (0 if phase == 'connect' else (1 if connector == 'spark' else 2))
        assert closed.count('cursor') == (0 if phase == 'connect' else (2 if connector == 'spark' else 1))
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['metadata', 'submission', 'query', 'result'])
@pytest.mark.parametrize('interruption', ['timeout', 'cancel'])
async def test_bigquery_profile_interruption_retains_job_and_client(
    monkeypatch, phase, interruption,
):
    """Bug-13113: every profiling phase retains its late job and client cleanup."""
    import asyncio
    import sys
    import threading
    from types import SimpleNamespace

    from shared import source_executor, source_introspection as owner

    loop = asyncio.get_running_loop()
    entered, cleanup_started = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    calls, closed, jobs = [], [], []

    def block():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(2), 'profile owner did not release its blocked job'

    class Job:
        state = 'RUNNING'

        def __init__(self, cardinality):
            self.cardinality = cardinality
            self.cancelled = False

        def done(self, **_bounds):
            if self.cardinality and phase == 'query' and self.state != 'DONE':
                loop.call_soon_threadsafe(entered.set)
                return False
            return True

        def cancel(self, **_bounds):
            self.cancelled = True
            self.state = 'DONE'
            release.set()

        def reload(self, **_bounds):
            pass

        def result(self, **_bounds):
            if self.cardinality and phase == 'result':
                block()
            return [(3,)] if self.cardinality else [(7,)]

    class Client:
        def get_table(self, *_args, **_kwargs):
            if phase == 'metadata':
                block()
                raise RuntimeError('metadata interrupted by client close')
            return SimpleNamespace(
                num_rows=7,
                schema=[SimpleNamespace(name='region', field_type='STRING', mode='NULLABLE')],
            )

        def query(self, sql, **_kwargs):
            calls.append(sql)
            job = Job(cardinality=len(calls) == 2)
            jobs.append(job)
            if job.cardinality and phase == 'submission':
                block()
            return job

        def close(self):
            closed.append(True)
            release.set()

    real_finish = source_executor._finish_source_cleanup

    async def finish(*args, **kwargs):
        cleanup_started.set()
        return await real_finish(*args, **kwargs)

    monkeypatch.setattr(source_executor, '_finish_source_cleanup', finish)
    monkeypatch.setattr(owner, '_get_source_timeout', lambda: 0.04 if interruption == 'timeout' else 30)
    monkeypatch.setattr(owner, '_open_bq_client', lambda *_args: (Client(), 'project'))
    # Bug-13236: status polls carry a per-call deadline from bigquery.retry.
    fake_retry = SimpleNamespace(DEFAULT_RETRY=SimpleNamespace(
        with_timeout=lambda seconds: SimpleNamespace(timeout=seconds)))
    monkeypatch.setitem(sys.modules, 'google.cloud.bigquery', SimpleNamespace(
        QueryJobConfig=SimpleNamespace, ScalarQueryParameter=lambda *args: args, retry=fake_retry,
    ))
    monkeypatch.setitem(sys.modules, 'google.cloud.bigquery.retry', fake_retry)
    task = asyncio.create_task(owner._profile_bq({}, {}, schema='owned', table='events'))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if interruption == 'cancel':
            task.cancel()
        await asyncio.wait_for(cleanup_started.wait(), 1)
        if phase == 'submission':
            assert not task.done(), 'late job must retain its submission owner'
            release.set()
        expected = owner.QueryTimeoutError if interruption == 'timeout' else asyncio.CancelledError
        with pytest.raises(expected):
            await asyncio.wait_for(asyncio.shield(task), 1)
        assert closed == [True]
        assert len(calls) == (0 if phase == 'metadata' else 2)
        if phase != 'metadata':
            assert jobs[-1].cancelled is True
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

@pytest.mark.asyncio
async def test_bigquery_search_reaches_a_literal_table_name_beyond_the_dataset_limit(monkeypatch):
    from types import SimpleNamespace
    from shared import source_introspection as owner

    class Client:
        def dataset(self, name, **kwargs):
            return SimpleNamespace(dataset_id=name, table=lambda table: (kwargs["project"], name, table))

        def get_table(self, ref, **kwargs):
            from google.api_core.exceptions import NotFound
            if ref != ("project", "sales", "zz_orders"):
                raise NotFound("missing")
            return SimpleNamespace(table_id=ref[-1], table_type="TABLE")

        def list_tables(self, dataset, *, max_results, **kwargs):
            names = [f"orders{i}" for i in range(210)] + ["zz_orders"]
            return [SimpleNamespace(table_id=name, table_type="TABLE") for name in names[:max_results]]

        def close(self):
            pass

    monkeypatch.setattr(owner, "_open_bq_client", lambda *_: (Client(), "project"))
    first, more = await owner._discover_tables_bq({}, {}, schema="sales")
    assert more and len(first) == 200
    assert await owner._discover_tables_bq({}, {}, schema="sales", table_filter="zz_orders") == (
        [{"schema": "sales", "table": "zz_orders", "type": "TABLE"}], False,
    )
    assert await owner._discover_tables_bq({}, {}, schema="sales", table_filter="missing") == ([], False)
