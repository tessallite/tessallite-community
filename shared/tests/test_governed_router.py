import httpx
import pytest

from shared.config.settings import get_settings
from shared.governed_router import execute_maintenance_query, explain_source_query


@pytest.mark.asyncio
async def test_maintenance_requests_use_the_operator_timeout(monkeypatch):
    monkeypatch.setattr(get_settings(), "GOVERNED_MAINTENANCE_TIMEOUT_SECONDS", 1.25)
    requests = {}
    payloads = {
        "/api/v1/explain": {"route_type": "source", "rewritten_query": "SELECT COUNT(*) FROM model"},
        "/api/v1/execute": {"rows": [{"n": 2}], "columns": ["n"]},
    }

    def respond(request):
        requests[request.url.path] = request.extensions["timeout"]
        return httpx.Response(200, json=payloads[request.url.path])

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **options: client(transport=httpx.MockTransport(respond), **options),
    )

    router_url = "http://query-router"
    sql = await explain_source_query(
        {"model_id": "model", "raw_query": "SELECT COUNT(*) FROM model"},
        "maintenance-token",
        router_url=router_url,
        route_error=lambda route: ValueError(f"Unexpected route: {route}"),
        security_error=ValueError("Applied row security"),
    )
    await execute_maintenance_query("model", sql, "maintenance-token", router_url=router_url)
    assert requests == {
        path: dict(connect=1.25, read=1.25, write=1.25, pool=1.25) for path in payloads
    }
