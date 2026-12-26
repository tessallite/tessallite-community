"""Bug-8383 — sliced governed KPI evaluation uses the user batch contract."""
from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest

from src import router_client
from src.dax import xmla_server
from src.dax.member_uname import qualify_member_uname
from shared.typed_member_ref import decode_member_key_token


class _Response:
    status_code = 200
    text = ""

    def json(self):
        return {
            "results": [
                {"kpi_id": "k-1", "value": 12.5, "status": 1},
            ],
        }


class _Client:
    last: dict = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def post(self, url, **kwargs):
        self.last = {"url": url, **kwargs}
        type(self).last = self.last
        return _Response()


@pytest.mark.asyncio
async def test_batch_kpi_call_forwards_filters_without_publish_marker(monkeypatch):
    monkeypatch.setattr(router_client.httpx, "AsyncClient", lambda **_kw: _Client())
    monkeypatch.setattr(
        router_client.settings,
        "MODEL_SERVICE_URL",
        "http://model-service",
    )

    result = await router_client.evaluate_kpi_batch(
        ["k-1"],
        model_id="m-1",
        project_id="p-1",
        tenant_slug="acme",
        jwt_token="user-jwt",
        filters=[
            {"dimension_id": "d-1", "operator": "eq", "value": "EMEA"},
        ],
        persona_id="persona-1",
    )

    assert result["k-1"]["value"] == 12.5
    assert _Client.last["url"].endswith("/models/m-1/kpis/evaluate-batch")
    assert _Client.last["json"]["filters"][0]["dimension_id"] == "d-1"
    assert _Client.last["params"] == {"persona_id": "persona-1"}
    assert _Client.last["headers"] == {"Authorization": "Bearer user-jwt"}


@pytest.mark.asyncio
@pytest.mark.parametrize("operator", ["eq", "in", "between"])
async def test_decimal_kpi_slicer_batch_request_preserves_exact_numeric_keys(monkeypatch, operator):
    """Bug-13353: XMLA decimal member keys survive the actual batch JSON request."""
    monkeypatch.setattr(router_client.httpx, "AsyncClient", lambda **_kw: _Client())
    monkeypatch.setattr(router_client.settings, "MODEL_SERVICE_URL", "http://model-service")

    key = Decimal("2.5000000000000000001")
    other = Decimal("3.4")
    member = qualify_member_uname("[Key].[Key]", "Key", [key])
    other_member = qualify_member_uname("[Key].[Key]", "Key", [other])
    if operator == "eq":
        where_expr = member
        expected = [key]
    elif operator == "in":
        where_expr = f"{{{member}, {other_member}}}"
        expected = [key, other]
    else:
        where_expr = f"{member}:{other_member}"
        expected = [key, other]
    where_filters = xmla_server._mdx_extract_where_filters(where_expr, {"Key"})
    filters = xmla_server._translate_kpi_slicer_filters(
        where_filters, [{"id": "dim-key", "name": "Key"}],
    )
    assert filters[0]["operator"] == operator

    await router_client.evaluate_kpi_batch(
        ["k-1"], model_id="m-1", project_id="p-1", tenant_slug="acme",
        jwt_token="user-jwt", filters=filters,
    )
    request = httpx.Request("POST", _Client.last["url"], json=_Client.last["json"])
    sent_filter = json.loads(request.content)["filters"][0]
    assert sent_filter["member_key_tokens"] is True
    sent_values = [sent_filter["value"]] if operator == "eq" else sent_filter["values"]
    decoded = [decode_member_key_token(value) for value in sent_values]
    assert decoded == expected
    assert all(type(value) is Decimal for value in decoded)
