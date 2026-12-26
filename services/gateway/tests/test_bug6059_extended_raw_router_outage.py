"""JDBC error recovery when the governed query router is unavailable."""
from __future__ import annotations

import httpx
import pytest

from src.jdbc.server import PGWireServer, SessionRevokedError


def _make_server() -> PGWireServer:
    server = PGWireServer()
    server._catalogue = None
    server._jwt_token = "token"
    server._tenant_slug = "tenant"
    server._client_kind = None
    server._looker_relations = set()
    server._tls_active = True
    server._session_vars = {}
    server._table_model_id = {"modelx": "model-1"}
    server._table_include_hidden = {"modelx": False}
    server._table_persona_id = {"modelx": None}
    server._table_query_name = {}
    server._table_columns = {
        "modelx": [
            {"name": "region", "kind": "dimension", "data_type": "text"},
            {"name": "revenue", "kind": "measure", "data_type": "numeric"},
        ]
    }
    return server


@pytest.mark.parametrize("extended", [False, True])
async def test_query_router_outage_returns_retryable_error(monkeypatch, extended):
    from test_jdbc_protocol_fidelity_h14 import _backend_frames, _run_loop

    def unavailable(request):
        raise httpx.ConnectError("private router address", request=request)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(unavailable), **kw),
    )
    server = _make_server()
    sql = "SELECT region FROM modelx"
    message = "Query router is temporarily unavailable. Retry shortly."

    if extended:
        cols, rows, error = await server._execute_for_extended(sql)
        assert cols is None and rows is None
        assert error == (message, "57P03")
    else:
        writer = await _run_loop(server, [("Q", sql.encode() + b"\x00")])
        frames = _backend_frames(writer.payload)
        assert [kind for kind, _ in frames] == ["E", "Z"]
        assert b"C57P03\x00" in frames[0][1]
        assert message.encode() in frames[0][1]
        assert b"private router address" not in frames[0][1]


async def test_raw_route_still_propagates_session_revocation(monkeypatch):
    import src.jdbc.server as jdbc_server

    async def fake_execute_query(**kwargs):
        raise SessionRevokedError("revoked")

    monkeypatch.setattr(jdbc_server, "execute_query", fake_execute_query)
    server = _make_server()

    with pytest.raises(SessionRevokedError):
        await server._execute_for_extended("SELECT region FROM modelx")
