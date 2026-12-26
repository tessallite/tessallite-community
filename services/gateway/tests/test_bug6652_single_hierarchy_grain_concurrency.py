"""Bug-6652: a pivot with ONE multi-level hierarchy ran its subtotal grain
queries one after another, while the multi-hierarchy path already used the
bounded concurrent fan-out (``_gather_bounded``). Both paths now share one
grain executor and the same bound.

Test escape: subtotal tests asserted results, not how the grain queries were
scheduled. Guard: this file. Tier: T1 (performance; numbers unchanged).
"""
from __future__ import annotations

import asyncio

import pytest
from defusedxml import ElementTree as ET

from src.dax import xmla_server
from src.router_client import QueryRouterError

_STATEMENT = """
SELECT {[Measures].[Amount]} ON COLUMNS,
  NON EMPTY Hierarchize({[Geo].[Geo].Members}) ON ROWS
FROM [m]
"""


async def _run(monkeypatch, fail_grain: bool = False):
    state = {"in_flight": 0, "max": 0, "calls": 0}

    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        return "model-1", "project-1", None, None

    async def fake_resolve_model_slug(*a, **kw):
        return "m"

    async def fake_measures(*a, **kw):
        return [{"id": "m1", "name": "Amount", "default_agg": "sum"}]

    async def fake_dims(*a, **kw):
        return [{"id": "d1", "name": "region", "source_column_id": "c1"},
                {"id": "d2", "name": "country", "source_column_id": "c2"},
                {"id": "d3", "name": "city", "source_column_id": "c3"}]

    async def fake_hiers(*a, **kw):
        # A level is its dimension by key attribute id, never by name (Bug-10628).
        return [{"name": "Geo", "levels": [
            {"name": "region", "ordinal": 0, "key_attribute_id": "c1"},
            {"name": "country", "ordinal": 1, "key_attribute_id": "c2"},
            {"name": "city", "ordinal": 2, "key_attribute_id": "c3"},
        ]}]

    async def fake_empty(*a, **kw):
        return []

    async def fake_execute_query(sql, model_id, tenant_slug, jwt_token,
                                 protocol="dax", **_kw):
        if _kw.get("grouping_sets"):
            raise QueryRouterError("Grouping sets are unavailable for this source.", 422)
        state["calls"] += 1
        state["in_flight"] += 1
        state["max"] = max(state["max"], state["in_flight"])
        try:
            await asyncio.sleep(0.05)
            if fail_grain and state["calls"] > 1:
                raise RuntimeError("grain failed")
            return {
                "columns": ["region", "country", "city", "Amount"],
                "rows": [{"region": "EU", "country": "FR", "city": "Paris",
                          "Amount": 10}],
            }
        finally:
            state["in_flight"] -= 1

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", fake_resolve_model_slug)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_dims)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_hiers)
    monkeypatch.setattr(xmla_server, "get_model_named_sets", fake_empty)
    monkeypatch.setattr(xmla_server, "execute_query", fake_execute_query)
    monkeypatch.setattr(xmla_server, "_subtotal_grain_concurrency", lambda: 4)

    envelope = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body><Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
    <Command><Statement>{_STATEMENT}</Statement></Command>
    <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
  </Execute></soap:Body>
</soap:Envelope>"""
    method_el = xmla_server._find_method(ET.fromstring(envelope))
    resp = await xmla_server._handle_execute(
        method_el, tenant_slug="demo", jwt_token="tok", session_id="",
    )
    return resp.body.decode("utf-8", "replace"), state


@pytest.mark.asyncio
async def test_single_hierarchy_grain_queries_run_concurrently(monkeypatch):
    body, state = await _run(monkeypatch)
    assert "Fault" not in body, body
    assert state["calls"] >= 3  # detail + at least two subtotal grains
    assert state["max"] >= 2, "subtotal grain queries ran one at a time"


@pytest.mark.asyncio
async def test_a_failed_grain_still_faults_the_whole_execute(monkeypatch):
    body, _ = await _run(monkeypatch, fail_grain=True)
    assert "A required subtotal query failed" in body
