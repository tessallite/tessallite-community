"""A web app on another origin can call the agent service with its usual headers.

Covers Bug-17345 (the shared web-app client headers) and Bug-17348 (the
streaming send's Idempotency-Key header).
"""
from __future__ import annotations

import httpx
import pytest

from src.main import app, origins

_PROJECT = "00000000-0000-4000-8000-000000000001"
_WEB_APP_HEADERS = "content-type,x-csrf-token,x-requested-with,x-tessallite-client"


async def _preflight(origin: str, method: str, path: str, headers: str) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        return await client.options(path, headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": headers,
        })


@pytest.mark.parametrize(("method", "path", "headers"), [
    ("GET", f"/api/v1/projects/{_PROJECT}/agent/config", _WEB_APP_HEADERS),
    ("POST", f"/api/v1/projects/{_PROJECT}/agent/conversations", _WEB_APP_HEADERS),
    ("POST", f"/api/v1/projects/{_PROJECT}/agent/conversations/{_PROJECT}/messages/stream",
     "accept,content-type,x-csrf-token,idempotency-key"),
])
async def test_an_approved_origin_may_send_the_web_app_headers(method, path, headers):
    assert origins, "the test settings must approve at least one browser origin"
    approved = await _preflight(origins[0], method, path, headers)
    assert approved.status_code == 200, approved.text
    assert approved.headers["access-control-allow-origin"] == origins[0]
    assert approved.headers["access-control-allow-credentials"] == "true"

    refused = await _preflight("https://not-approved.example", method, path, headers)
    assert refused.status_code == 400
    assert "access-control-allow-origin" not in refused.headers
