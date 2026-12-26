"""XMLA sign-in keeps its address quota through the model-service relay."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import asdict

import httpx
import pytest
from prometheus_client import REGISTRY
from pydantic import SecretStr
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from shared.config import bootstrap
from shared.middleware.internal_bypass import (
    FAILED_PASSWORD_ATTEMPT_HEADER, LOGIN_CLIENT_ADDRESS_HEADER, internal_request_headers,
)
from shared.middleware.rate_limiter import attach_limiter, build_limiter
from shared.tests.login_quota_fixtures import address_quota_transport  # noqa: F401
from src.dax import auth_basic, credential_cache, windows_auth
from src.dax.auth_basic import BasicAuthMiddleware
from src.jdbc.throttle import JdbcConnectionGovernor
from src.router_client import WindowsLoginResult
from test_gateway_session_revocation import _mint_jwt

pytestmark = pytest.mark.usefixtures("address_quota_transport")

_SOAP = "<Envelope><Body><Discover/></Body></Envelope>"


def _basic(user: str, pw: str) -> dict:
    raw = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


def _reject_401():
    raise httpx.HTTPStatusError(
        "401 Unauthorized",
        request=httpx.Request("POST", "http://model-service/login"),
        response=httpx.Response(401),
    )


async def _accept_session(_token):
    return None


def _build_app(monkeypatch) -> Starlette:
    check_password = auth_basic.login_discover
    check_windows = auth_basic.login_windows

    async def verify(request):
        payload = await request.json()
        try:
            if request.url.path.endswith("/windows"):
                result = await check_windows(**payload)
                request.state.failed_password_attempt = result.failed_password_attempt
                return JSONResponse(asdict(result))
            jwt = await check_password(payload["username"], payload["password"])
            return JSONResponse({"jwt": jwt})
        except httpx.HTTPStatusError as exc:
            request.state.failed_password_attempt = (
                exc.response.status_code == 401
                or exc.response.headers.get(FAILED_PASSWORD_ATTEMPT_HEADER) == "true"
            )
            return JSONResponse({}, status_code=exc.response.status_code)

    authority = Starlette(routes=[
        Route("/auth/login/discover", verify, methods=["POST"]),
        Route("/auth/login/windows", verify, methods=["POST"]),
    ])
    attach_limiter(authority, build_limiter(), login_only=True)

    async def exchange(path, ip, payload):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=authority), base_url="http://model-service",
        ) as model:
            response = await model.post(path, json=payload, headers={
                **internal_request_headers(), LOGIN_CLIENT_ADDRESS_HEADER: ip,
            })
        response.raise_for_status()
        return response.json()

    async def relay_basic(username, password, *, client_ip):
        return (await exchange("/auth/login/discover", client_ip, {
            "username": username, "password": password,
        }))["jwt"]

    async def relay_windows(**kwargs):
        return WindowsLoginResult(**await exchange("/auth/login/windows", kwargs["client_ip"], kwargs))

    monkeypatch.setattr(auth_basic, "login_discover", relay_basic)
    monkeypatch.setattr(auth_basic, "login_windows", relay_windows)

    async def echo(request):
        return JSONResponse({"jwt": getattr(request.state, "jwt_token", "")})

    gateway = Starlette(routes=[Route("/api/v1/xmla", echo, methods=["POST"])])
    gateway.add_middleware(BasicAuthMiddleware)
    return gateway


def _build_client(monkeypatch) -> TestClient:
    return TestClient(_build_app(monkeypatch), client=("192.0.2.1", 40000))


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    credential_cache._reset_for_tests()
    # Per-identity governor left at a threshold these tests never reach, so
    # only the per-client limiter bucket is under test.
    gov = JdbcConnectionGovernor(
        max_conn_per_ip=0, max_auth_failures=100, auth_failure_window_seconds=60
    )
    monkeypatch.setattr(auth_basic, "get_governor", lambda: gov)
    monkeypatch.setattr(bootstrap, "_SNAPSHOT", {})
    yield
    credential_cache._reset_for_tests()


def test_failed_logins_across_accounts_are_rate_limited_by_default(monkeypatch):
    metric = "tessallite_rate_limit_rejections_total"
    before = REGISTRY.get_sample_value(metric)
    upstream = {"n": 0}

    async def _reject(username, password):
        upstream["n"] += 1
        _reject_401()

    monkeypatch.setattr(auth_basic, "login_discover", _reject)
    client = _build_client(monkeypatch)

    # A different account each time: the per-identity governor never fires.
    limit = bootstrap.system_snapshot_get("rate_limit.login_per_minute")
    for i in range(limit):
        resp = client.post(
            "/api/v1/xmla", content=_SOAP, headers=_basic(f"user{i}@x.com", "guess")
        )
        assert resp.status_code == 401
    assert upstream["n"] == limit
    assert REGISTRY.get_sample_value(metric) == before

    resp = client.post(
        "/api/v1/xmla", content=_SOAP, headers=_basic("fresh@x.com", "guess")
    )
    assert resp.status_code == 429
    assert REGISTRY.get_sample_value(metric) == before + 1
    assert resp.headers.get("Retry-After") == "60"
    assert upstream["n"] == limit, "a throttled login reached the relay"


def test_successful_logins_and_cached_bursts_do_not_consume_the_bucket(monkeypatch):
    calls = []

    async def _accept(username, password):
        calls.append(username)
        return _mint_jwt(sub=username)

    monkeypatch.setattr(auth_basic, "login_discover", _accept)
    monkeypatch.setattr(auth_basic, "validate_session_upstream", _accept_session)
    client = _build_client(monkeypatch)

    # More successful logins than the limit, then a cached burst.
    limit = bootstrap.system_snapshot_get("rate_limit.login_per_minute")
    for i in range(limit + 2):
        resp = client.post(
            "/api/v1/xmla", content=_SOAP, headers=_basic(f"user{i}@x.com", "right")
        )
        assert resp.status_code == 200
    for _ in range(limit + 2):
        resp = client.post(
            "/api/v1/xmla", content=_SOAP, headers=_basic("user0@x.com", "right")
        )
        assert resp.status_code == 200
    assert len(calls) == limit + 2


def test_zero_login_ceiling_leaves_the_bucket_off(monkeypatch):
    limit = bootstrap.system_snapshot_get("rate_limit.login_per_minute")
    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.enabled", True)
    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.login_per_minute", 0)

    async def _reject(username, password):
        _reject_401()

    monkeypatch.setattr(auth_basic, "login_discover", _reject)
    client = _build_client(monkeypatch)

    for i in range(limit + 2):
        resp = client.post(
            "/api/v1/xmla", content=_SOAP, headers=_basic(f"user{i}@x.com", "guess")
        )
        assert resp.status_code == 401


def test_refused_windows_legs_do_not_exhaust_basic_login_bucket(monkeypatch):
    monkeypatch.setattr(windows_auth, "enabled", lambda: True)
    calls = {"windows": 0, "basic": 0}

    async def _windows(**_kwargs):
        calls["windows"] += 1
        return WindowsLoginResult(user="password-user@example.com")

    async def _basic_login(username, _password):
        calls["basic"] += 1
        return _mint_jwt(sub=username)

    monkeypatch.setattr(auth_basic, "login_windows", _windows)
    monkeypatch.setattr(auth_basic, "login_discover", _basic_login)
    monkeypatch.setattr(auth_basic, "validate_session_upstream", _accept_session)
    client = _build_client(monkeypatch)
    for _ in range(15):
        refused = client.post(
            "/api/v1/xmla", content=_SOAP,
            headers={"Authorization": "NTLM TlRMTVNTUAAD"},
        )
        assert refused.status_code == 401
        assert refused.headers.get_list("www-authenticate") == ['Basic realm="Analysis Services"']
        accepted = client.post(
            "/api/v1/xmla", content=_SOAP,
            headers=_basic("password-user@example.com", "password"),
        )
        assert accepted.status_code == 200
    assert calls == {"windows": 15, "basic": 1}


def test_exhausted_basic_bucket_still_offers_basic_on_windows_leg(monkeypatch):
    monkeypatch.setattr(windows_auth, "enabled", lambda: True)

    async def _reject(_username, _password):
        _reject_401()

    monkeypatch.setattr(auth_basic, "login_discover", _reject)
    client = _build_client(monkeypatch)
    for i in range(bootstrap.system_snapshot_get("rate_limit.login_per_minute")):
        assert client.post("/api/v1/xmla", content=_SOAP, headers=_basic(f"wrong{i}@x.com", "guess")).status_code == 401
    refused = client.post(
        "/api/v1/xmla", content=_SOAP,
        headers={"Authorization": "NTLM TlRMTVNTUAAD"},
    )
    assert refused.status_code == 401
    assert refused.headers.get_list("www-authenticate") == ['Basic realm="Analysis Services"']
    assert client.post(
        "/api/v1/xmla", content=_SOAP,
        headers=_basic("another@x.com", "guess"),
    ).status_code == 429


async def test_parallel_basic_failures_are_reserved_before_the_exchange(monkeypatch):
    limit = 2
    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.login_per_minute", limit)
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def reject(username, _password):
        calls.append(username)
        if len(calls) == limit:
            entered.set()
        await release.wait()
        _reject_401()

    monkeypatch.setattr(auth_basic, "login_discover", reject)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_build_app(monkeypatch)), base_url="http://gateway",
    ) as client:
        async def login(i):
            return await client.post("/api/v1/xmla", content=_SOAP, headers=_basic(f"user{i}@x.com", "guess"))

        first = [asyncio.create_task(login(i)) for i in range(limit)]
        try:
            await asyncio.wait_for(entered.wait(), 5)
            excess = await asyncio.wait_for(asyncio.gather(login(2), login(3)), 5)
        finally:
            release.set()
            completed = await asyncio.gather(*first)
        assert [response.status_code for response in excess] == [429, 429]
        assert [response.status_code for response in completed] == [401, 401]
        assert (await login(4)).status_code == 429
        assert len(calls) == limit


async def test_xmla_trusts_forwarded_addresses_only_from_the_frontend_peer(monkeypatch):
    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.login_per_minute", 1)
    monkeypatch.setattr(auth_basic._settings, "GATEWAY_XMLA_PROXY_HOST", "192.0.2.1")

    async def reject(_username, _password):
        _reject_401()

    monkeypatch.setattr(auth_basic, "login_discover", reject)
    app = _build_app(monkeypatch)

    async def login(peer, forwarded):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=(peer, 40000)), base_url="http://gateway",
        ) as client:
            headers = {**_basic("user@example.com", "guess"), "X-Forwarded-For": forwarded}
            return (await client.post("/api/v1/xmla", content=_SOAP, headers=headers)).status_code

    assert await login("192.0.2.1", "198.51.100.1") == 401
    assert await login("192.0.2.1", "198.51.100.1") == 429
    assert await login("192.0.2.1", "198.51.100.2") == 401
    assert await login("192.0.2.2", "198.51.100.1") == 401
    assert await login("192.0.2.2", "198.51.100.3") == 429

    # A deployment with an ingress ahead of nginx keys on the address that
    # ingress appended. A client prefix in the chain cannot change the key.
    monkeypatch.setattr(auth_basic._settings, "GATEWAY_XMLA_PROXY_HOPS", 2)
    assert await login("192.0.2.1", "198.51.100.4, 198.51.100.6, 192.0.2.3") == 401
    assert await login("192.0.2.1", "198.51.100.5, 198.51.100.6, 192.0.2.3") == 429


async def test_hosted_xmla_ingress_uses_the_authenticated_frontends_client_address(monkeypatch):
    """Hosted clients have separate quotas while direct clients use their peer (Bug-15230)."""
    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.login_per_minute", 1)
    secret = "relay-test-credential"
    monkeypatch.setattr(auth_basic._settings, "GATEWAY_XMLA_PROXY_TOKEN", SecretStr(secret))
    monkeypatch.setattr(auth_basic._settings, "GATEWAY_XMLA_PROXY_HOPS", 2)

    checks = []

    async def reject(username, _password):
        checks.append(username)
        _reject_401()

    monkeypatch.setattr(auth_basic, "login_discover", reject)
    app = _build_app(monkeypatch)

    async def login(peer, forwarded, proof, username):
        headers = list(_basic(username, "guess").items())
        headers.append(("X-Forwarded-For", forwarded))
        headers.extend(("X-Tessallite-XMLA-Proxy-Token", value) for value in proof)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=(peer, 40000)), base_url="http://gateway",
        ) as client:
            return (await client.post("/api/v1/xmla", content=_SOAP, headers=headers)).status_code

    proxy, direct = "192.0.2.1", "192.0.2.2"
    first = "198.51.100.1, 192.0.2.3"
    second = "198.51.100.2, 192.0.2.3"
    assert await login(proxy, first, [secret], "first@example.com") == 401
    assert await login(proxy, "203.0.113.1, " + first, [secret], "other-account@example.com") == 429
    assert await login(proxy, second, [secret], "second@example.com") == 401
    assert await login(direct, first, [], "direct@example.com") == 401
    assert await login(direct, "198.51.100.3, 192.0.2.3", ["wrong"], "untrusted@example.com") == 429
    assert await login(direct, "198.51.100.4, 192.0.2.3", [secret, "wrong"], "duplicate@example.com") == 429
    assert checks == ["first@example.com", "second@example.com", "direct@example.com"]


@pytest.mark.parametrize("authority_outage", [False, True])
def test_windows_password_rejections_exhaust_the_same_client_allowance(monkeypatch, authority_outage):
    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.login_per_minute", 2)
    monkeypatch.setattr(windows_auth, "enabled", lambda: True)
    calls = []

    async def windows(**kwargs):
        calls.append(kwargs["token"])
        if kwargs["token"] == "negotiation":
            return WindowsLoginResult(challenge="server-challenge", handshake="handshake")
        if authority_outage:
            httpx.Response(
                503, request=httpx.Request("POST", "http://model-service/login/windows"),
                headers={FAILED_PASSWORD_ATTEMPT_HEADER: "true"},
            ).raise_for_status()
        return WindowsLoginResult(failed_password_attempt=True)

    monkeypatch.setattr(auth_basic, "login_windows", windows)
    client = _build_client(monkeypatch)
    for _ in range(2):
        challenge = client.post(
            "/api/v1/xmla", content=_SOAP, headers={"Authorization": "NTLM negotiation"},
        )
        assert challenge.headers["WWW-Authenticate"] == "NTLM server-challenge"
        refused = client.post(
            "/api/v1/xmla", content=_SOAP, headers={"Authorization": "NTLM password-proof"},
        )
        if authority_outage:
            assert refused.status_code == 503
        else:
            assert refused.headers["WWW-Authenticate"] == 'Basic realm="Analysis Services"'
    refused = client.post(
        "/api/v1/xmla", content=_SOAP, headers={"Authorization": "NTLM negotiation"},
    )
    assert refused.headers["WWW-Authenticate"] == 'Basic realm="Analysis Services"'
    assert calls == ["negotiation", "password-proof"] * 2
