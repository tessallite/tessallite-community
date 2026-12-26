"""Bug-9894 / Bug-13230: governed KPI values cross HTTP and JDBC unchanged.

Live/cached choice and statement execution are guarded at the query-router
owner in test_kpi_table_query.py. These guards retain the actual transport and
PostgreSQL numeric encoding boundary.
"""
from __future__ import annotations

from decimal import Decimal
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from src.jdbc.server import PGWireServer
from src.jdbc import protocol as proto

MODEL = "11111111-1111-1111-1111-111111111111"
PERSONA = "22222222-2222-2222-2222-222222222222"


def _server(monkeypatch):
    server = PGWireServer()
    server._tenant_slug = "acme"
    server._jwt_token = "jwt"
    server._table_model_id = {"sales$KPIs": MODEL}
    server._table_include_hidden = {"sales$KPIs": False}
    server._table_persona_id = {"sales$KPIs": PERSONA}
    server._table_query_name = {}
    server._table_columns = {"sales$KPIs": [
        {"name": field, "data_type": "numeric", "kind": "measure"}
        for field in ("value", "target", "trend_pct")
    ]}
    monkeypatch.setattr(server, "_revalidate_session", AsyncMock())
    return server


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [42.0, Decimal("1.234567890123456789"), 9007199254740993, Decimal("9007199254740993.125")])
async def test_live_producer_response_survives_http_and_jdbc_numeric_encoding(monkeypatch, value):
    """Bug-12362 / Bug-13230: the real HTTP consumer retains every numeric digit."""
    requests = []

    def owner(request):
        requests.append(request)
        field = json.loads(request.content)["raw_query"].split()[1]
        return httpx.Response(200, json={
            "columns": [field], "rows": [{field: str(value)}],
            "kpi_artifact_skip_reason": "default_filters_live",
        })

    actual_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: actual_client(transport=httpx.MockTransport(owner), **kw))
    server = _server(monkeypatch)
    for field in ("value", "target", "trend_pct"):
        sql = f'SELECT {field} FROM "sales$KPIs"'
        columns, rows, error = await server._execute_for_extended(sql)
        assert error is None
        assert Decimal(str(rows[0][0])) == Decimal(str(value))
        assert proto.data_row(rows[0], [1], [proto.OID_NUMERIC]) == proto.data_row(
            [Decimal(str(value))], [1], [proto.OID_NUMERIC],
        )
        payload = json.loads(requests[-1].content)
        assert payload["raw_query"] == sql
        assert payload["persona_id"] == PERSONA
        assert requests[-1].headers["authorization"] == "Bearer jwt"
    assert len(requests) == 3, "one original statement per field; no gateway live fallback"


@pytest.mark.asyncio
async def test_failed_governed_evaluation_is_an_error_not_an_empty_scorecard(monkeypatch):
    message = "Governed KPI evaluation unavailable: Target query failed"

    def owner(request):
        return httpx.Response(503, json={"detail": {
            "message": message, "sqlstate": "58000",
        }})

    actual_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: actual_client(transport=httpx.MockTransport(owner), **kw))
    columns, rows, error = await _server(monkeypatch)._execute_for_extended('SELECT value FROM "sales$KPIs"')
    assert rows is None
    assert error == (message, "58000")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_f1_restricted_jdbc_scorecard_matches_native_postgres():
    """F1: the shared statement owner agrees with native exact NUMERIC."""
    import asyncpg
    from shared.tests.real_pg import require_real_pg_urls
    from shared.semantic.kpi_rowset import evaluate_kpi_query
    from sqlalchemy.engine import make_url

    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    connection = await asyncpg.connect(make_url(url).set(drivername="postgresql").render_as_string(hide_password=False))
    exact = Decimal("9007199254740993.125")
    columns = ["value", "target", "trend_pct"]
    rows = [{field: str(exact) for field in columns}]
    source = '(SELECT $1::numeric AS value, $1::numeric AS target, $1::numeric AS trend_pct) AS k'
    try:
        for field in columns:
            for expression in (field, f"SUM({field})", f"MAX({field})", "COUNT(*)"):
                sql = f'SELECT {expression} FROM "sales$KPIs" WHERE {field} = {exact}'
                _, actual, error = evaluate_kpi_query(sql, columns, rows)
                expected = await connection.fetch(sql.replace('"sales$KPIs"', source), exact)
                assert error is None
                assert actual == [list(row.values()) for row in expected]
    finally:
        await connection.close()
