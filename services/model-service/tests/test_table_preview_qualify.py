"""Table preview reads the relation governed queries read.

The preview renders the registered table's stored physical name as written,
on the table's own source, and never applies a source default schema or a
BigQuery project, so it reads exactly what a governed query reads.

``qualify_physical_name`` stays the calendar storage resolver; its tests
below cover that owner only.
"""
import asyncio
import types
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
import httpx
import pytest

from src.api import table_preview
from src.api._table_qualify import qualify_physical_name


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _make_connection(conn_type, config=None, creds=None):
    conn = MagicMock()
    conn.connection_type = conn_type
    conn.config = config or {}
    if creds is not None:
        from shared.security.credential_crypto import encrypt_json
        conn.encrypted_credentials = encrypt_json(creds)
    else:
        conn.encrypted_credentials = None
    return conn


def _make_source(config=None, default_schema=None):
    source = MagicMock()
    source.config = config or {}
    source.default_schema = default_schema
    return source


# ---------------------------------------------------------------------------
# resolver: BigQuery
# ---------------------------------------------------------------------------

class TestQualifyBigQuery:
    def test_bare_name_gets_project_and_dataset(self):
        conn = _make_connection(
            "bigquery",
            creds={"project_id": "my-project", "service_account_json": "{}"},
        )
        source = _make_source(config={"schema": "demo_data"})
        assert (
            qualify_physical_name("store_sales", conn, source)
            == "my-project.demo_data.store_sales"
        )

    def test_dataset_prefixed_name_gets_project(self):
        conn = _make_connection(
            "bigquery",
            creds={"project_id": "my-project", "service_account_json": "{}"},
        )
        source = _make_source()
        assert (
            qualify_physical_name("demo_data.store_sales", conn, source)
            == "my-project.demo_data.store_sales"
        )

    def test_already_fully_qualified_passes_through(self):
        conn = _make_connection(
            "bigquery",
            creds={"project_id": "my-project", "service_account_json": "{}"},
        )
        source = _make_source()
        assert (
            qualify_physical_name("proj.ds.store_sales", conn, source)
            == "proj.ds.store_sales"
        )

    def test_dataset_only_when_project_unknown(self):
        conn = _make_connection("bigquery")
        source = _make_source(config={"dataset": "analytics"})
        assert (
            qualify_physical_name("store_sales", conn, source)
            == "analytics.store_sales"
        )

    def test_schema_already_contains_project_no_duplication(self):
        conn = _make_connection(
            "bigquery",
            creds={"project_id": "tessallite-io", "service_account_json": "{}"},
        )
        source = _make_source(config={"schema": "tessallite-io.demo_data"})
        assert (
            qualify_physical_name("store_sales", conn, source)
            == "tessallite-io.demo_data.store_sales"
        )


# ---------------------------------------------------------------------------
# resolver: PostgreSQL (preserve existing behaviour)
# ---------------------------------------------------------------------------

class TestQualifyPostgreSQL:
    def test_dotted_name_passes_through_unchanged(self):
        conn = _make_connection("postgresql")
        source = _make_source(default_schema="public")
        # Existing behaviour: an already-dotted physical_name is used verbatim.
        assert (
            qualify_physical_name("public.orders", conn, source)
            == "public.orders"
        )

    def test_bare_name_no_schema_stays_bare(self):
        conn = _make_connection("postgresql")
        source = _make_source()
        assert qualify_physical_name("orders", conn, source) == "orders"

    def test_bare_name_uses_default_schema(self):
        conn = _make_connection("postgresql")
        source = _make_source(default_schema="analytics")
        assert (
            qualify_physical_name("orders", conn, source)
            == "analytics.orders"
        )


# ---------------------------------------------------------------------------
# Bug-5480: cross-connector qualify parity (proves calendar.py consolidation)
# ---------------------------------------------------------------------------

class TestCrossConnectorQualifyParity:
    """Verify qualify_physical_name produces correct results for every
    connector type, especially BigQuery backticks vs double-quotes for
    non-BQ connectors. This guards the Bug-5480 consolidation: calendar.py
    now delegates to _table_qualify.qualify_physical_name instead of carrying
    its own duplicate qualifier."""

    def test_redshift_dotted_passes_through(self):
        conn = _make_connection("redshift")
        source = _make_source(default_schema="analytics")
        assert qualify_physical_name("analytics.orders", conn, source) == "analytics.orders"

    def test_redshift_bare_name_uses_schema(self):
        conn = _make_connection("redshift")
        source = _make_source(config={"schema": "analytics"})
        assert qualify_physical_name("orders", conn, source) == "analytics.orders"

    def test_snowflake_dotted_passes_through(self):
        conn = _make_connection("snowflake")
        source = _make_source(default_schema="PUBLIC")
        assert qualify_physical_name("PUBLIC.orders", conn, source) == "PUBLIC.orders"

    def test_snowflake_bare_name_uses_schema(self):
        conn = _make_connection("snowflake")
        source = _make_source(config={"schema": "ANALYTICS"})
        assert qualify_physical_name("orders", conn, source) == "ANALYTICS.orders"

    def test_sqlserver_dotted_passes_through(self):
        conn = _make_connection("sqlserver")
        source = _make_source(default_schema="dbo")
        assert qualify_physical_name("dbo.orders", conn, source) == "dbo.orders"

    def test_sqlserver_bare_name_uses_schema(self):
        conn = _make_connection("sqlserver")
        source = _make_source(config={"schema": "dbo"})
        assert qualify_physical_name("orders", conn, source) == "dbo.orders"

    def test_hadoop_spark_dotted_passes_through(self):
        conn = _make_connection("hadoop_spark")
        source = _make_source(default_schema="default")
        assert qualify_physical_name("default.orders", conn, source) == "default.orders"

    def test_hadoop_spark_bare_name_uses_schema(self):
        conn = _make_connection("hadoop_spark")
        source = _make_source(config={"schema": "warehouse"})
        assert qualify_physical_name("orders", conn, source) == "warehouse.orders"


# ---------------------------------------------------------------------------
# preview handler: the registered relation on the table's own source
# ---------------------------------------------------------------------------

_PROJECT_ID = uuid.uuid4()
_MODEL_ID = uuid.uuid4()
_TABLE_ID = uuid.uuid4()


def _preview(connector, physical_name, *, source_config=None, default_schema=None,
             creds=None, count=False, rows=None, failure=None):
    """Run the real preview handler; return the router calls and the response."""
    source = types.SimpleNamespace(
        id=uuid.uuid4(), model_id=_MODEL_ID,
        config=source_config or {}, default_schema=default_schema,
    )
    table = types.SimpleNamespace(
        id=_TABLE_ID, model_id=_MODEL_ID, source_id=source.id, physical_name=physical_name,
    )
    db = MagicMock()
    db.scalar = AsyncMock(side_effect=[table, source])

    async def _db_gen(*_a, **_kw):
        yield db

    page = rows or [{"id": 1}]
    introspect = AsyncMock(
        side_effect=failure or [(page, list(page[0])), ([{"cnt": 1}], ["cnt"])],
    )
    with (
        patch.object(table_preview, "get_tenant_db", _db_gen),
        patch.object(table_preview, "ensure_model_in_project", AsyncMock()),
        patch.object(table_preview, "resolve_source_connection",
                     AsyncMock(return_value=_make_connection(connector, creds=creds))),
        patch.object(table_preview, "_extract_bearer", return_value="token"),
        patch.object(table_preview, "_introspect_via_router", introspect),
    ):
        response = asyncio.run(table_preview.preview_table(
            MagicMock(), _PROJECT_ID, _MODEL_ID, _TABLE_ID, page=0, page_size=50,
            count=count, current_user=types.SimpleNamespace(tenant_id="t"),
        ))
    return source, introspect.await_args_list, response


class TestPreviewReadsRegisteredRelation:
    def test_bare_name_ignores_source_default_schema(self):
        source, calls, response = _preview(
            "postgresql", "orders", default_schema="analytics",
            source_config={"schema": "analytics"}, count=True,
        )
        assert [call.args[1] for call in calls] == [
            'SELECT * FROM "orders" LIMIT 51 OFFSET 0',
            'SELECT COUNT(*) AS cnt FROM "orders"',
        ]
        assert {call.kwargs["source_id"] for call in calls} == {str(source.id)}
        assert response.rows == [{"id": 1}]
        assert response.total_rows == 1

    def test_bigquery_dataset_name_gets_no_project_prefix(self):
        _source, calls, _response = _preview(
            "bigquery", "demo_data.store_sales", source_config={"schema": "other"},
            creds={"project_id": "my-project", "service_account_json": "{}"},
        )
        assert calls[0].args[1] == "SELECT * FROM `demo_data`.`store_sales` LIMIT 51 OFFSET 0"

    def test_three_part_name_keeps_each_part_one_identifier(self):
        _source, calls, _response = _preview("snowflake", "Sales.Reporting.Orders")
        sql = calls[0].args[1]
        assert sql.startswith('SELECT * FROM "Sales"."Reporting"."Orders"')

    def test_literal_bracket_name_reads_that_table_not_the_plain_one(self):
        _source, calls, _response = _preview("postgresql", "public.[orders]")
        assert calls[0].args[1] == 'SELECT * FROM "public"."[orders]" LIMIT 51 OFFSET 0'

    def test_empty_identifier_is_refused_before_any_source_read(self):
        with pytest.raises(HTTPException) as refused:
            _preview("postgresql", "reporting..orders")
        assert refused.value.status_code == 422


def test_preview_shows_large_integers_and_exact_decimals_digit_for_digit():
    """Bug-14601: the browser reads JSON numbers as doubles, so a whole number
    beyond 2^53 - 1 or an exact decimal reaches it as text, unrounded."""
    row = {
        "id": 42,
        "big_key": 9_007_199_254_740_993,
        "negative_key": -9_007_199_254_740_993,
        "amount": Decimal("12345678901234567.1234567891"),
        "ratio": 0.5,
    }
    _source, _calls, response = _preview("postgresql", "orders", rows=[row])
    assert response.rows == [{
        "id": 42,
        "big_key": "9007199254740993",
        "negative_key": "-9007199254740993",
        "amount": "12345678901234567.1234567891",
        "ratio": 0.5,
    }]


@pytest.mark.parametrize(("failure", "status"), [
    (httpx.ConnectError("http://query-router:8002 refused"), 503),
    (httpx.ReadTimeout("http://query-router:8002 timed out"), 503),
    (KeyError("rows from http://query-router:8002"), 502),
])
def test_preview_failure_never_returns_the_internal_error_text(failure, status):
    """Bug-13792: a fault between the services is logged, not sent to the browser.

    Bug-18863: an unreachable router is temporary, so the modeller may retry."""
    with pytest.raises(HTTPException) as failed:
        _preview("postgresql", "orders", failure=failure)
    assert failed.value.status_code == status
    assert "query-router" not in failed.value.detail


def test_preview_carries_the_routers_cost_cap_refusal_to_the_modeller():
    """Bug-14796: a cost-cap refusal reaches the preview as the router's 422 and safe text."""
    from shared.error_sanitizer import CLIENT_MESSAGES, SourceFault

    refusal = CLIENT_MESSAGES[SourceFault.COST_LIMIT]
    transport = httpx.MockTransport(lambda _request: httpx.Response(422, json={"detail": refusal}))
    real_client = httpx.AsyncClient
    with (
        patch.object(table_preview, "release_task_sessions", AsyncMock()),
        patch.object(table_preview.httpx, "AsyncClient",
                     lambda *a, **kw: real_client(*a, **{**kw, "transport": transport})),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(table_preview._introspect_via_router(str(_MODEL_ID), "SELECT 1", "token"))
    assert (refused.value.status_code, refused.value.detail) == (422, refusal)
