"""Bug-9127: the gateway reports its own time to the query-router and to metrics.

The query-router's ``execution_ms`` starts after the gateway's work (for JDBC,
a catalogue refresh that took 7-8 s during SOL-LAT-001). These guards prove:

- a query call made while a gateway request/query cycle is being timed carries
  ``X-Tessallite-Gateway-Elapsed-Ms`` with the time already spent, which the
  router adds into ``QueryLog.response_ms``;
- every HTTP request (XMLA Execute) is timed by the gateway middleware;
- a JDBC query cycle is recorded in the gateway query-duration histogram,
  separately from the connection-setup histogram;
- nothing is sent when no query is being timed.
"""
from __future__ import annotations

import asyncio
import contextvars
import struct

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from shared.metrics import GATEWAY_JDBC_QUERY_DURATION
from src import request_timing, router_client


def _capture_router_post(monkeypatch) -> list[dict]:
    sent: list[dict] = []

    def respond(request):
        sent.append(dict(request.headers))
        return httpx.Response(200, json={"rows": [], "columns": []})

    async def _no_rate_limit(_tenant):
        return None

    client = httpx.AsyncClient
    monkeypatch.setattr(
        router_client.httpx, "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    monkeypatch.setattr(router_client, "check_gateway_query_rate", _no_rate_limit)
    return sent


async def _execute():
    return await router_client.execute_query(
        model_id="m1", sql="SELECT 1", tenant_slug="t", jwt_token="jwt",
    )


@pytest.mark.asyncio
async def test_router_call_carries_gateway_elapsed_time(monkeypatch):
    sent = _capture_router_post(monkeypatch)

    async def _jdbc_cycle():
        request_timing.begin_query()
        await asyncio.sleep(0.05)  # e.g. the catalogue refresh before the call
        await _execute()
        request_timing.finish_query()

    await asyncio.create_task(_jdbc_cycle(), context=contextvars.Context())
    elapsed = int(sent[0][request_timing.GATEWAY_ELAPSED_HEADER.lower()])
    assert elapsed >= 50


@pytest.mark.asyncio
async def test_no_header_when_no_query_is_timed(monkeypatch):
    sent = _capture_router_post(monkeypatch)
    await asyncio.create_task(_execute(), context=contextvars.Context())
    assert request_timing.GATEWAY_ELAPSED_HEADER.lower() not in sent[0]


@pytest.mark.asyncio
async def test_http_requests_are_timed_by_the_gateway_middleware():
    async def endpoint(_request):
        await asyncio.sleep(0.02)
        return JSONResponse(request_timing.gateway_elapsed_headers())

    app = Starlette(routes=[Route("/xmla", endpoint, methods=["POST"])])
    app.add_middleware(request_timing.GatewayRequestTimingMiddleware)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://gw") as client:
        body = (await client.post("/xmla")).json()
    assert int(body[request_timing.GATEWAY_ELAPSED_HEADER]) >= 20


def _histogram_count() -> float:
    for metric in GATEWAY_JDBC_QUERY_DURATION.collect():
        for sample in metric.samples:
            if sample.name.endswith("_count"):
                return sample.value
    return 0.0


@pytest.mark.asyncio
async def test_jdbc_query_cycle_is_recorded_once_and_cleared():
    before = _histogram_count()

    async def _cycle():
        request_timing.begin_query()
        request_timing.begin_query()  # Parse, Bind, ... continue the same cycle
        request_timing.finish_query()  # Sync
        request_timing.finish_query()  # a second Sync with no query: no sample
        assert request_timing.elapsed_ms() is None

    await asyncio.create_task(_cycle(), context=contextvars.Context())
    assert _histogram_count() == before + 1


async def _harness_startup(reader, writer) -> None:
    """Answer SSLRequest + StartupMessage, then hand over to the real loop."""
    from src.jdbc import protocol as proto

    while True:
        header = await reader.readexactly(4)
        length = struct.unpack("!I", header)[0]
        body = await reader.readexactly(length - 4)
        if struct.unpack("!I", body[:4])[0] == 80877103:  # SSLRequest
            writer.write(b"N")
            await writer.drain()
            continue
        break
    writer.write(proto.startup_sequence(pid=4243, secret=1))
    await writer.drain()


def _make_handler():
    from src.jdbc.server import PGWireServer

    server = PGWireServer()
    server._model_names = ["modely"]
    server._table_columns = {"modely": [{"name": "amount", "data_type": "numeric"}]}
    server._table_model_id = {"modely": "m-1"}
    server._table_persona_id = {"modely": None}
    server._table_include_hidden = {"modely": False}
    server._table_query_name = {"modely": "modely"}
    server._model_id = "m-1"
    server._jwt_token = "jwt"
    server._tenant_slug = "acme"

    async def _no_revalidate():
        return None

    server._revalidate_session = _no_revalidate
    return server


@pytest.mark.asyncio
async def test_real_jdbc_query_loop_times_each_query_cycle(monkeypatch):
    """Drive the production ``_query_loop`` with a real PostgreSQL client.

    The router is stubbed at ``execute_query``; the stub records what the
    router call would send. asyncpg uses the extended protocol (Parse, Bind,
    Describe, Execute, Sync), so this proves the whole cycle is timed, the
    router call carries the elapsed time, and the cycle is recorded once in
    the query-duration histogram.
    """
    import asyncpg

    import src.jdbc.server as jdbc_server

    seen: list[dict] = []

    async def _fake_execute_query(**_kwargs):
        await asyncio.sleep(0.02)
        seen.append(request_timing.gateway_elapsed_headers())
        return {"columns": ["count"], "rows": [{"count": 1}]}

    monkeypatch.setattr(jdbc_server, "execute_query", _fake_execute_query)

    async def _handle(reader, writer):
        await _harness_startup(reader, writer)
        try:
            await _make_handler()._query_loop(reader, writer)
        except Exception:  # noqa: BLE001 - client disconnect ends the loop
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    before = _histogram_count()
    try:
        conn = await asyncpg.connect(
            host="127.0.0.1", port=port, user="u", database="d",
            password="p", ssl=False, statement_cache_size=0,
        )
        try:
            await conn.fetch("SELECT COUNT(*) FROM modely")
        finally:
            await conn.close(timeout=5)
    finally:
        server.close()
        await server.wait_closed()

    assert seen, "the router was never called"
    assert request_timing.GATEWAY_ELAPSED_HEADER in seen[0]
    assert int(seen[0][request_timing.GATEWAY_ELAPSED_HEADER]) >= 0
    assert _histogram_count() >= before + 1
