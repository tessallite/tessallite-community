"""Bug-9979: ordinary XMLA Execute must not wait on unrelated named sets."""
from __future__ import annotations

import asyncio
import time

import httpx
import pytest
from defusedxml import ElementTree as ET

from src.dax import xmla_server as xs
from src import router_client
from shared.semantic.named_set_deadline import NAMED_SET_DEADLINE_HEADER


@pytest.mark.asyncio
async def test_qualified_query_proceeds_when_named_set_catalogue_is_unavailable(monkeypatch):
    mdx = "SELECT {[Measures].[Revenue]} ON COLUMNS FROM [modelx]"
    exec_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>{mdx}</Statement></Command>
      <Properties><PropertyList><Catalog>model_1</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    async def fake_resolve_model_id(*_args, **_kwargs):
        return "model-1", "proj-1", None, None

    async def fake_resolve_model_slug(*_args, **_kwargs):
        return "modelx"

    async def fake_meta(**_kwargs):
        return (
            [{"id": "m1", "name": "Revenue", "default_agg": "sum"}],
            [{"id": "d1", "name": "Region", "source": "column"}],
            [],
        )

    async def unavailable(*_args, **_kwargs):
        raise httpx.ConnectError("connection refused")

    def stop_after_named_set_gate(*_args, **_kwargs):
        raise ValueError("reached the next Execute validation stage")

    monkeypatch.setattr(xs, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xs, "_resolve_model_slug", fake_resolve_model_slug)
    monkeypatch.setattr(xs, "_load_model_metadata_cached", fake_meta)
    monkeypatch.setattr(xs, "get_model_named_sets", unavailable)
    # Parameter parsing precedes the named-set lookup. Stop at the existing
    # slicer validation after that lookup so this guard observes its boundary.
    monkeypatch.setattr(xs, "_assert_slicer_is_translatable", stop_after_named_set_gate)

    root = ET.fromstring(exec_xml)
    response = await xs._handle_execute(
        xs._find_method(root),
        tenant_slug="acme",
        jwt_token="tok",
        session_id="s1",
    )

    assert response.status_code == 200
    assert b"reached the next Execute validation stage" in response.body


@pytest.mark.asyncio
async def test_required_named_set_timeout_returns_readable_soap_fault(monkeypatch):
    mdx = "SELECT {[Measures].[Revenue]} ON 0, {[Saved Set]} ON 1 FROM [modelx]"
    exec_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>{mdx}</Statement></Command>
      <Properties><PropertyList><Catalog>model_1</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    async def fake_resolve_model_id(*_args, **_kwargs):
        return "model-1", "proj-1", None, None

    async def fake_resolve_model_slug(*_args, **_kwargs):
        return "modelx"

    async def fake_meta(**_kwargs):
        return (
            [{"id": "m1", "name": "Revenue", "default_agg": "sum"}],
            [{"id": "d1", "name": "Region", "source": "column"}],
            [],
        )

    async def timeout(*_args, **_kwargs):
        request = httpx.Request("GET", "http://model-service/named-sets")
        raise httpx.ReadTimeout("timed out", request=request)

    monkeypatch.setattr(xs, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xs, "_resolve_model_slug", fake_resolve_model_slug)
    monkeypatch.setattr(xs, "_load_model_metadata_cached", fake_meta)
    monkeypatch.setattr(xs, "get_model_named_sets", timeout)

    root = ET.fromstring(exec_xml)
    response = await xs._handle_execute(
        xs._find_method(root),
        tenant_slug="acme",
        jwt_token="tok",
        session_id="s1",
    )

    body = response.body.decode()
    assert response.status_code == 200
    assert response.headers["retry-after"] == "1"
    assert "Fault" in body
    assert "saved named-set catalogue could not be checked" in body
    assert "query was refused" in body


@pytest.mark.asyncio
async def test_reference_lookup_can_receive_proved_sets_with_a_short_gateway_budget(monkeypatch):
    async_client = httpx.AsyncClient
    monkeypatch.setattr(router_client, "_t_medium", lambda: 0.25)
    proved = {"name": "Available", "expression": "{[Customer].[Customer].Members}"}

    async def model_service(request):
        # A proof is stalled. Simulate the server returning the already
        # proved definition before the lookup caller has to stop waiting.
        deadline = float(request.headers.get(NAMED_SET_DEADLINE_HEADER, time.time() + 60))
        try:
            async with asyncio.timeout((deadline - time.time()) * 0.8):
                await asyncio.Event().wait()
        except TimeoutError:
            pass
        return httpx.Response(200, json=[proved])

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx.MockTransport(model_service), **kwargs,
    ))
    async with asyncio.timeout(0.5):
        rows = await router_client.get_model_named_sets(
            "model", "tenant", "caller", project_id="project",
            reference_names=["Available", "Unavailable"],
        )
    assert rows == [proved]
