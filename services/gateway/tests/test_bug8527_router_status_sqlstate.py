"""Bug-8527: a query-router error without an explicit SQLSTATE reached JDBC
clients as 42601 (syntax error) whatever its HTTP status, so a retryable
server condition looked like a client typo. The SQLSTATE now follows the
status; parse/bind refusals stay 42601 and an explicit SQLSTATE still wins."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from src.jdbc.server import _router_error_sqlstate
from src.router_client import QueryRouterError


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (503, "57P03"),
        (408, "57014"),
        (504, "57014"),
        (409, "55000"),
        (413, "54000"),
        (429, "53400"),
        (502, "58000"),
        (500, "XX000"),
        (403, "42501"),
        (400, "42601"),
        (422, "42601"),
    ],
)
def test_status_maps_to_sqlstate(status, expected):
    assert _router_error_sqlstate(QueryRouterError("x", status)) == expected


def test_explicit_sqlstate_wins():
    assert _router_error_sqlstate(QueryRouterError("x", 503, sqlstate="0A000")) == "0A000"


def _query_transport(monkeypatch, handler):
    from src import router_client

    async def admit(*args, **kwargs):
        return None

    client_type = httpx.AsyncClient
    monkeypatch.setattr(router_client, "check_gateway_query_rate", admit)
    monkeypatch.setattr(
        router_client.httpx, "AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(handler), **kwargs),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_type", [httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout],
)
async def test_blank_upstream_timeout_becomes_typed_gateway_deadline(monkeypatch, error_type):
    """Bug-11049. Test escape: HTTP error statuses, not transport timeouts.
    Guard: real httpx POST/client normalization and existing SQLSTATE owner;
    a gateway deadline does not assert source cancellation. Tier: T3.
    """
    from src.router_client import execute_query

    error = error_type("")
    requests = []

    def unavailable(request):
        requests.append(request)
        raise error

    _query_transport(monkeypatch, unavailable)
    with pytest.raises(QueryRouterError) as exc:
        await execute_query("model-1", "SELECT region FROM modelx", "tenant", "test-token")
    assert len(requests) == 1
    assert exc.value.status_code == 504
    assert exc.value.detail.strip()
    assert exc.value.__cause__ is error
    assert _router_error_sqlstate(exc.value) == "57014"


@pytest.mark.asyncio
async def test_composition_refusal_retains_router_classification(monkeypatch):
    from src.router_client import execute_query

    detail = {"message": "No common fact group", "error_type": "composed_query_unsupported"}
    _query_transport(monkeypatch, lambda request: httpx.Response(422, json={"detail": detail}))
    with pytest.raises(QueryRouterError) as exc:
        await execute_query("model-1", "SELECT region FROM modelx", "tenant", "test-token")
    assert exc.value.status_code == 422
    assert exc.value.error_type == "composed_query_unsupported"
    assert exc.value.detail == detail["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [408, 504])
async def test_upstream_timeout_response_retains_server_detail(monkeypatch, status):
    from src.router_client import execute_query

    detail = "Source query exceeded its statement timeout."
    _query_transport(monkeypatch, lambda request: httpx.Response(status, json={"detail": detail}))
    with pytest.raises(QueryRouterError) as exc:
        await execute_query("model-1", "SELECT region FROM modelx", "tenant", "test-token")
    assert (exc.value.status_code, exc.value.detail) == (status, detail)
    assert _router_error_sqlstate(exc.value) == "57014"


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [asyncio.CancelledError, httpx.ConnectError])
async def test_upstream_cancellation_and_connection_failure_keep_their_categories(
    monkeypatch, error_type,
):
    from src.router_client import execute_query

    error = error_type("interrupted")

    def unavailable(request):
        raise error

    _query_transport(monkeypatch, unavailable)
    expected = QueryRouterError if error_type is httpx.ConnectError else error_type
    with pytest.raises(expected) as exc:
        await execute_query("model-1", "SELECT region FROM modelx", "tenant", "test-token")
    if error_type is httpx.ConnectError:
        # A router that cannot be reached is a retryable condition, not a
        # statement error, and keeps its cause for the log.
        assert exc.value.__cause__ is error
        assert exc.value.status_code == 503
        assert _router_error_sqlstate(exc.value) == "57P03"
    else:
        assert exc.value is error


@pytest.mark.asyncio
async def test_gateway_deadline_sends_only_typed_error_then_recovers(monkeypatch):
    """Bug-11049: the real client and PGWire handler must not deliver a blank
    syntax error, a descriptor, partial rows or a success tag on deadline."""
    from test_bug9235_asyncpg_binary_text_params import _FakeWriter, _make_server
    from test_jdbc_protocol_fidelity_h14 import _backend_frames

    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ReadTimeout("")
        return httpx.Response(200, json={"columns": ["region"], "rows": [{"region": "EU"}]})

    _query_transport(monkeypatch, respond)
    server = _make_server()
    failed = _FakeWriter()
    await server._handle_query("SELECT region FROM modelx", failed)
    frames = _backend_frames(failed.payload)
    assert [kind for kind, _ in frames] == ["E", "Z"]
    fields = {field[:1]: field[1:] for field in frames[0][1].split(b"\x00") if field}
    assert fields[b"C"] == b"57014"
    assert fields[b"M"]
    assert frames[1][1] == b"I"
    recovered = _FakeWriter()
    await server._handle_query("SELECT region FROM modelx", recovered)
    assert [kind for kind, _ in _backend_frames(recovered.payload)] == ["T", "D", "C", "Z"]
    assert len(calls) == 2
