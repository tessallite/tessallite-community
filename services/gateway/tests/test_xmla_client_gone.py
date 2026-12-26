"""A request whose client has gone away is stopped, so what it holds is released."""
from __future__ import annotations

import asyncio

import httpx
import pytest
from defusedxml import ElementTree as ET

from src.dax import xmla_server


class _Request:
    method = "POST"
    headers = {"content-length": "10"}

    def __init__(self):
        self.closed = asyncio.Event()

    async def body(self):
        return b"<Envelope/>"

    async def receive(self):
        await self.closed.wait()
        return {"type": "http.disconnect"}


@pytest.mark.asyncio
async def test_the_work_of_a_request_is_stopped_when_its_client_closes_the_connection():
    held = {"open": False, "released": False}

    @xmla_server._stops_when_client_gone
    async def endpoint(request):
        held["open"] = True
        try:
            await asyncio.Event().wait()  # a downstream call that never answers
        finally:
            held["released"] = True

    request = _Request()
    task = asyncio.ensure_future(endpoint(request))
    while not held["open"]:
        await asyncio.sleep(0)
    request.closed.set()
    response = await task
    assert held["released"] and response.status_code == 499


@pytest.mark.asyncio
async def test_a_request_that_finishes_is_answered_as_before():
    @xmla_server._stops_when_client_gone
    async def endpoint(request):
        return "answer"

    assert await endpoint(_Request()) == "answer"


@pytest.mark.asyncio
@pytest.mark.parametrize("downstream_status", [None, 401, 500])
async def test_xmla_http_boundary_returns_a_safe_soap_fault(downstream_status):
    """Bug-14672 and Bug-14673."""
    address = "http://model-service.internal/api/models"

    @xmla_server._stops_when_client_gone
    async def endpoint(request):
        if downstream_status is None:
            raise RuntimeError(f"Unexpected failure fetching {address}")
        httpx.Response(downstream_status, request=httpx.Request("GET", address)).raise_for_status()

    response = await endpoint(_Request())
    root = ET.fromstring(response.body)
    reason = root.findtext(".//{*}faultstring")
    assert reason is not None
    assert address not in reason
    assert root.find(".//{*}Error").get("Description") == reason
    if downstream_status == 401:
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"].startswith("Basic ")
        assert reason == "Authentication required."
    else:
        assert response.status_code == 200
        assert "could not complete" in reason
        assert "Reference" in reason
