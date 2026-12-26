"""Bug-6301 / Bug-10265: catalog import warnings.

Bug-6301: every catalog request asks for at most 200 tables and the import
used to stop there without saying so. A full page now adds a
``catalog_import.results_truncated`` warning.

Bug-10265: catalog-import warnings were English strings. They are now
catalogue-coded records, as the other importers produce, so the screen can
show them in the user's language.
"""
from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from sqlglot import exp

from shared.connector_qualify import is_date_anchor_type, registered_relation
from shared.importers.import_warnings import ImportWarningResponse
from shared.type_family import parse_scalar_type, resolve_source_scalar_type
from src.api import catalog_import as module


def _patch_transport(monkeypatch, handler):
    monkeypatch.setattr(
        module,
        "_ssrf_safe_client",
        lambda api_url: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def _om_rows(n: int) -> list[dict]:
    return [{"name": f"t{i}", "columns": [{"name": "id", "dataType": "INT"}]} for i in range(n)]


@pytest.mark.asyncio
async def test_catalog_name_limit_precedes_fetch(monkeypatch):
    app = FastAPI()
    app.include_router(module.router)
    app.dependency_overrides[module.require_tenant_admin] = lambda: MagicMock(tenant_id=uuid.uuid4())
    monkeypatch.setattr(module, "enforce_demo_source_locked", AsyncMock())
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"data": []})

    _patch_transport(monkeypatch, handler)
    url = f"/projects/{uuid.uuid4()}/import/catalog"
    body = dict(catalog_type="openmetadata", api_url="https://om.test", api_token="token")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as client:
        invalid = await client.post(url, json=dict(body, model_name="x" * 256))
        assert invalid.status_code == 422
        assert not seen
        valid = await client.post(url, json=dict(body, model_name="x" * 255))
        assert valid.status_code == 200
        assert len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("count, truncated", [(200, True), (3, False)])
async def test_openmetadata_full_page_reports_truncation(monkeypatch, count, truncated):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        rows = _om_rows(count)
        rows[:2] = [
            {"name": "orders", "fullyQualifiedName": f"warehouse.{database}.public.orders",
             **({"database": {"name": database}, "databaseSchema": {"name": "public"}} if truncated else {})}
            for database in ("sales_eu", "sales_us")
        ]
        return httpx.Response(200, json={"data": rows})

    _patch_transport(monkeypatch, handler)
    tables, warnings = await module._fetch_openmetadata("https://om.test", "tok", None)

    assert len(tables) == count
    assert [[p.name for p in registered_relation(t["physical_name"]).parts] for t in tables[:2]] == [
        ["sales_eu", "public", "orders"], ["sales_us", "public", "orders"],
    ]
    assert seen[0].url.params["limit"] == "200"
    codes = [(w.code, w.params) for w in warnings]
    assert codes == ([("catalog_import.results_truncated", {"limit": 200})] if truncated else [])
    assert all(isinstance(w, ImportWarningResponse) for w in warnings)


@pytest.mark.asyncio
async def test_alation_full_page_reports_truncation(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"name": f"t{i}", "schema_name": "sales", "columns": []} for i in range(200)])

    _patch_transport(monkeypatch, handler)
    tables, warnings = await module._fetch_alation("https://al.test", "tok", None)
    assert tables[0]["physical_name"] == "sales.t0"
    assert [w.code for w in warnings] == ["catalog_import.results_truncated"]


@pytest.mark.asyncio
async def test_datahub_full_page_reports_truncation_and_sends_the_limit(monkeypatch):
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        results = [{"entity": {"name": f"t{i}"}} for i in range(200)]
        return httpx.Response(200, json={"data": {"search": {"searchResults": results}}})

    _patch_transport(monkeypatch, handler)
    _tables, warnings = await module._fetch_datahub("https://dh.test", "tok", "sales")
    assert bodies[0]["variables"] == {"q": "sales", "count": 200}
    assert [w.code for w in warnings] == ["catalog_import.results_truncated"]


@pytest.mark.asyncio
async def test_empty_catalog_returns_coded_warning(monkeypatch):
    monkeypatch.setattr(module, "enforce_demo_source_locked", AsyncMock())
    monkeypatch.setitem(module._FETCHERS, "datahub", AsyncMock(return_value=([], [])))

    result = await module.import_from_catalog(
        project_id=uuid.uuid4(),
        body=module.CatalogImportRequest(
            catalog_type="datahub", api_url="https://dh.test", api_token="tok",
        ),
        current_user=MagicMock(tenant_id=uuid.uuid4()),
    )

    assert result.models_created == 0
    assert [(w.code, w.severity, w.source) for w in result.warnings] == [
        ("catalog_import.no_tables_found", "warning", "catalog_import"),
    ]
    payload = result.model_dump()
    assert isinstance(payload["warnings"][0], dict)


@pytest.mark.asyncio
async def test_datahub_preserves_qualified_table_and_edited_field_description(monkeypatch):
    entity = {
        "name": "sales.orders",
        "schemaMetadata": {"fields": [
            {"fieldPath": "placed", "nativeDataType": "timestamp(6)", "description": "Raw"},
            {"fieldPath": "code", "description": "Original"},
            {"fieldPath": "order_date", "nativeDataType": "date"},
            {"fieldPath": "recorded_at", "nativeDataType": "timestamp without time zone"},
            {"fieldPath": "received_at", "nativeDataType": "timestamp with time zone"},
            {"fieldPath": "opening_time", "nativeDataType": "time"},
            {"fieldPath": "registered_at", "nativeDataType": "smalldatetime"},
        ]},
        "editableSchemaMetadata": {"editableSchemaFieldInfo": [
            {"fieldPath": "placed", "description": "Order time"},
        ]},
    }
    reply = {"data": {"search": {"searchResults": [{"entity": entity}]}}}
    _patch_transport(monkeypatch, lambda request: httpx.Response(200, json=reply))
    tables, _ = await module._fetch_datahub("https://dh.test", "token", None)
    bundle, *_ = module._catalog_to_bundle(tables, str(uuid.uuid4()), "orders", "Orders")
    draft = bundle["models"][0]
    assert draft["tables"][0]["physical_name"] == "sales.orders"
    dimensions = {d["source_column_id"]: d for d in draft["dimensions"]}
    assert {
        col["column_name"]: (col["data_type"], dimensions[col["id"]]["is_time_dim"],
                             dimensions[col["id"]]["description"])
        for col in draft["columns"]
    } == {
        "placed": ("timestamp(6)", True, "Order time"),
        "code": ("string", False, "Original"),
        "order_date": ("date", True, None),
        "recorded_at": ("timestamp without time zone", True, None),
        "received_at": ("timestamp with time zone", True, None),
        "opening_time": ("time", False, None),
        "registered_at": ("smalldatetime", True, None),
    }
    registered = next(c["data_type"] for c in draft["columns"] if c["column_name"] == "registered_at")
    assert is_date_anchor_type(registered)
    assert parse_scalar_type(resolve_source_scalar_type(registered, "sqlserver")).this == exp.DType.TIMESTAMP


@pytest.mark.asyncio
async def test_openmetadata_uses_only_consistent_temporal_declarations(monkeypatch):
    columns = [
        {"name": "received", "dataType": "TIMESTAMPZ", "dataTypeDisplay": "timestamp with time zone"},
        {"name": "sent", "dataType": "TIMESTAMPZ"},
        {"name": "recorded", "dataType": "TIMESTAMP", "dataTypeDisplay": "timestamp(6) without time zone"},
        {"name": "created", "dataType": "TIMESTAMP"},
        {"name": "ordered", "dataType": "DATE"},
        {"name": "opening", "dataType": "TIME"},
        {"name": "closing", "dataType": "TIME", "dataTypeDisplay": "time(3)"},
        {"name": "conflict", "dataType": "TIMESTAMPZ", "dataTypeDisplay": "timestamp without time zone"},
        {"name": "label", "dataType": "TIMESTAMP", "dataTypeDisplay": "timestamp of sale"},
    ]
    reply = {"data": [{"name": "orders", "columns": columns}]}
    _patch_transport(monkeypatch, lambda request: httpx.Response(200, json=reply))
    tables, _ = await module._fetch_openmetadata("https://om.test", "token", None)
    bundle, *_ = module._catalog_to_bundle(tables, str(uuid.uuid4()), "orders", "Orders")
    draft = bundle["models"][0]
    flags = {d["source_column_id"]: d["is_time_dim"] for d in draft["dimensions"]}
    assert {
        c["column_name"]: (c["data_type"], flags[c["id"]]) for c in draft["columns"]
    } == {
        "received": ("timestamp with time zone", True),
        "sent": ("TIMESTAMPTZ", True),
        "recorded": ("timestamp(6) without time zone", True),
        "created": ("TIMESTAMP", True),
        "ordered": ("date", True),
        "opening": ("TIME", False),
        "closing": ("time(3)", False),
        "conflict": ("TIMESTAMPTZ", True),
        "label": ("TIMESTAMP", True),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("vendor, content", [
    ("datahub", b'{"data":{"search":{"searchResults":[{"entity":{"name":"sales..orders"}}]}}}'),
    ("datahub", b'{"data":{"search":{"searchResults":[{"entity":{"name":"a.b.c.d"}}]}}}'),
    ("openmetadata", b'{"data":[{"name":"orders","fullyQualifiedName":"svc.db..orders"}]}'),
    ("openmetadata", b'{"data":[{"name":"orders","database":{"name":"db"}}]}'),
    ("alation", b'[{"name":"sales..orders"}]'),
    ("alation", b'[{"name":"c.orders","schema_name":"a.b"}]'),
    ("datahub", b'{"errors":[{}],"data":null}'),
    ("datahub", b'{"data":{"search":{"searchResults":[{"entity":null}]}}}'),
    ("openmetadata", b'{"data":[{"name":"orders","columns":[{"name":"id"},{"name":"id"}]}]}'),
    ("openmetadata", b'<html>unavailable</html>'),
    ("openmetadata", b'{"data":[{"name":"ok"},{"name":null}]}'),
    ("alation", json.dumps([{"name": "orders", "columns": [
        {"name": "received_at", "column_type": "timestamp" + "x" * 56},
    ]}]).encode()),
    ("alation", b'{"message":"invalid"}'),
    ("alation", b'[{"name":"orders","columns":[null]}]'),
])
async def test_bad_catalog_reply_is_an_upstream_error(monkeypatch, vendor, content):
    monkeypatch.setattr(module, "enforce_demo_source_locked", AsyncMock())
    _patch_transport(monkeypatch, lambda request: httpx.Response(200, content=content))
    with pytest.raises(module.HTTPException) as error:
        await module.import_from_catalog(
            project_id=uuid.uuid4(),
            body=module.CatalogImportRequest(
                catalog_type=vendor, api_url="https://catalog.test", api_token="token",
            ),
            current_user=MagicMock(tenant_id=uuid.uuid4()),
        )
    assert error.value.status_code == 502
    assert "invalid catalog response" in error.value.detail
