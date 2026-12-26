"""Bug-11288 — an empty-Catalog Discover on ``/xmla/{tenant}`` logs in to that tenant.

Excel and Power BI open with a Discover that carries no Catalog. The middleware
had nothing to read the tenant from and paid the cross-tenant discovery login
(one password check per active tenant), although the URL names the tenant.
"""
from __future__ import annotations

import base64

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from src.dax import credential_cache
from src.dax.auth_basic import BasicAuthMiddleware

_EMPTY_CATALOG = "<Envelope><Body><Discover><Properties><PropertyList/></Properties></Discover></Body></Envelope>"


def _client() -> TestClient:
    async def echo(request):
        await request.body()
        return JSONResponse({"jwt": getattr(request.state, "jwt_token", "")})

    app = Starlette(routes=[
        Route("/api/v1/xmla", echo, methods=["POST"]),
        Route("/api/v1/xmla/{tenant_slug}", echo, methods=["POST"]),
    ])
    app.add_middleware(BasicAuthMiddleware)
    return TestClient(app)


def _basic() -> dict:
    raw = base64.b64encode(b"admin@acme-demo.com:pw").decode()
    return {"Authorization": f"Basic {raw}"}


@pytest.fixture(autouse=True)
def _reset_cache():
    credential_cache._reset_for_tests()
    yield
    credential_cache._reset_for_tests()


@pytest.fixture
def calls(monkeypatch):
    seen: list[tuple[str, str]] = []
    known = {"acme-demo"}

    async def login_for_token(tenant, username, password, **_relay):
        seen.append(("tenant", tenant))
        if tenant not in known:
            raise httpx.HTTPStatusError(
                "404", request=httpx.Request("POST", "http://ms/login"),
                response=httpx.Response(404),
            )
        return f"jwt-{tenant}"

    async def login_discover(username, password, **_relay):
        seen.append(("discover", ""))
        return "jwt-discover"

    monkeypatch.setattr("src.dax.auth_basic.login_for_token", login_for_token)
    monkeypatch.setattr("src.dax.auth_basic.login_discover", login_discover)
    return seen


def test_tenant_path_logs_in_to_that_tenant_only(calls):
    resp = _client().post("/api/v1/xmla/acme-demo", content=_EMPTY_CATALOG, headers=_basic())
    assert resp.status_code == 200
    assert calls == [("tenant", "acme-demo")]
    assert resp.json()["jwt"] == "jwt-acme-demo"


def test_unknown_path_tenant_never_falls_through_to_another_tenant(calls):
    resp = _client().post("/api/v1/xmla/no-such", content=_EMPTY_CATALOG, headers=_basic())
    assert resp.status_code == 401
    assert calls == [("tenant", "no-such")]


def test_rejected_password_on_path_tenant_never_discovers_another_tenant(monkeypatch):
    seen = []

    async def login_for_token(tenant, _username, _password, **_relay):
        seen.append(("tenant", tenant))
        raise httpx.HTTPStatusError(
            "401", request=httpx.Request("POST", "http://ms/login"),
            response=httpx.Response(401),
        )

    async def login_discover(_username, _password, **_relay):
        seen.append(("discover", ""))
        return "jwt-other-tenant"

    monkeypatch.setattr("src.dax.auth_basic.login_for_token", login_for_token)
    monkeypatch.setattr("src.dax.auth_basic.login_discover", login_discover)
    response = _client().post("/api/v1/xmla/acme-demo", content=_EMPTY_CATALOG, headers=_basic())
    assert response.status_code == 401
    assert seen == [("tenant", "acme-demo")]


def test_server_endpoint_without_tenant_keeps_discovery(calls):
    resp = _client().post("/api/v1/xmla", content=_EMPTY_CATALOG, headers=_basic())
    assert resp.status_code == 200
    assert calls == [("discover", "")]


def test_path_tenant_scopes_cached_credentials_and_ignores_other_catalog(monkeypatch):
    calls = []

    async def login_for_token(tenant, _username, _password, **_relay):
        calls.append(tenant)
        return f"jwt-{tenant}"

    monkeypatch.setattr("src.dax.auth_basic.login_for_token", login_for_token)
    client = _client()
    catalog = "<Envelope><Body><Discover><Properties><PropertyList><Catalog>other__project__model</Catalog></PropertyList></Properties></Discover></Body></Envelope>"
    a = client.post("/api/v1/xmla/acme-demo", content=catalog, headers=_basic())
    b = client.post("/api/v1/xmla/other", content=_EMPTY_CATALOG, headers=_basic())
    assert (a.json()["jwt"], b.json()["jwt"]) == ("jwt-acme-demo", "jwt-other")
    assert calls == ["acme-demo", "other"]
