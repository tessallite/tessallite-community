"""Bug-9453: KPI cells carry the Execute's XMLA <Parameters>.

The Execute maps <Parameters> to ``app.<name>`` session variables for every
query it runs, but the governed KPI evaluations it delegates to the
model-service were sent without them, so a KPI cell used the model's default
parameter values while the rest of the pivot used the supplied ones.

Test escape: the KPI evaluation clients had no parameter channel to test.
Guard: this module and the model-service ``test_bug9453_kpi_session_vars``.
Tier: T2.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from src import router_client
from src.dax import xmla_server

_VARS = {"app.region": "EU"}
_MEASURES = [{"id": "m-fee", "name": "fee_amount", "default_agg": "sum"}]
_KPI = {
    "id": "kpi-aa", "name": "aa", "display_name": "aa",
    "value_measure_id": "m-fee", "target_type": "static",
    "target_value": 10000.0, "direction": "higher_is_better",
    "status_expression": None,
}


class _Client:
    sent: dict = {}

    def __init__(self, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def post(self, url, **kwargs):
        _Client.sent = kwargs
        if url.endswith("evaluate-batch"):
            payload = {"results": [{"kpi_id": "k1", "value": 1.0}]}
        else:
            payload = {"value": 1.0}
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))


@pytest.mark.asyncio
async def test_single_kpi_evaluation_sends_the_parameters(monkeypatch):
    monkeypatch.setattr(router_client.httpx, "AsyncClient", _Client)

    await router_client.evaluate_kpi_governed(
        "k1", "m1", "p1", "acme", "jwt", session_vars=_VARS,
    )
    assert _Client.sent["json"] == {"session_vars": _VARS}

    await router_client.evaluate_kpi_governed("k1", "m1", "p1", "acme", "jwt")
    assert _Client.sent["json"] is None


@pytest.mark.asyncio
async def test_batch_kpi_evaluation_sends_the_parameters(monkeypatch):
    monkeypatch.setattr(router_client.httpx, "AsyncClient", _Client)

    await router_client.evaluate_kpi_batch(
        ["k1"], "m1", "p1", "acme", "jwt", session_vars=_VARS,
    )
    assert _Client.sent["json"]["session_vars"] == _VARS

    await router_client.evaluate_kpi_batch(["k1"], "m1", "p1", "acme", "jwt")
    assert "session_vars" not in _Client.sent["json"]


@pytest.mark.asyncio
async def test_kpi_member_cell_forwards_the_execute_parameters():
    with patch.object(
        xmla_server, "get_model_kpis", new=AsyncMock(return_value=[dict(_KPI)]),
    ), patch.object(
        xmla_server, "evaluate_kpi_governed",
        new=AsyncMock(return_value={"value": 5.0}),
    ) as mock_eval:
        await xmla_server._maybe_resolve_kpi_members(
            statement='SELECT FROM [modely] WHERE (KPIValue("aa"))',
            model_id="model-1", project_id="proj-1", tenant_slug="acme",
            jwt_token="jwt", measures_meta=_MEASURES, dimensions_meta=[],
            hierarchy_level_dim_map={}, hierarchy_default_dim_map={},
            dim_names=set(), model_slug="modely", persona_id=None,
            is_technical_view=True, session_vars=_VARS,
        )

    assert mock_eval.await_args.kwargs["session_vars"] == _VARS
