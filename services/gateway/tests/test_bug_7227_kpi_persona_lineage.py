"""Bug-10395: the gateway consumes the model-service KPI visibility verdict.

Owner's 14.4b decision supersedes Bug-7227's local lineage comparison. These
checks pin the persona on the owner call and XMLA's remaining native member
eligibility without making another visibility decision.
"""
from __future__ import annotations

import pytest

import src.router_client as router_client
from src.dax.kpi_persona_filter import filter_kpis_for_native_xmla


@pytest.mark.asyncio
async def test_gateway_requests_persona_filtered_kpis(monkeypatch):
    seen = {}

    class Response:
        def raise_for_status(self):
            return None
        def json(self):
            return [{"id": "allowed", "name": "Revenue"}]

    class Client:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, url, *, headers, params):
            seen.update(url=url, params=params)
            return Response()

    monkeypatch.setattr(router_client.httpx, "AsyncClient", Client)
    rows = await router_client.get_model_kpis(
        "model", "tenant", "token", project_id="project", persona_id="persona",
    )
    assert seen["params"] == {"deployed_only": "true", "persona_id": "persona"}
    assert rows == [{"id": "allowed", "name": "Revenue"}]


def test_native_xmla_keeps_only_addressable_owner_rows():
    """Native Discover and Execute use one member capability check."""
    owner_rows = [
        {"id": "one", "name": "One", "native_metadata": {"value_measure_id": "revenue"}},
        {"id": "two", "name": "Two", "native_metadata": {"value_measure_id": "margin"}},
    ]
    assert filter_kpis_for_native_xmla(owner_rows, [{"id": "revenue", "name": "Revenue"}]) == owner_rows[:1]
