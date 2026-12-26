"""XMLA forwards the client address and counts checked password failures locally."""
from __future__ import annotations

import base64

import httpx
import pytest
from prometheus_client import REGISTRY
from shared.middleware.internal_bypass import FAILED_PASSWORD_ATTEMPT_HEADER
from src.dax import auth_basic, credential_cache
from src.dax.auth_basic import BasicAuthMiddleware, _throttle_key
from src.jdbc.throttle import JdbcConnectionGovernor
from src.router_client import LoginProtocolError
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

_SOAP_NO_CATALOG = "<Envelope><Body><Discover/></Body></Envelope>"
_TEST_IP = "192.0.2.10"


def _basic(user: str, pw: str) -> dict:
    raw = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


def _reject_401():
    """Model service rejected a checked password."""
    raise httpx.HTTPStatusError(
        "401 Unauthorized",
        request=httpx.Request("POST", "http://model-service/login"),
        response=httpx.Response(401, headers={FAILED_PASSWORD_ATTEMPT_HEADER: "true"}),
    )


def _build_client(*, peer: tuple[str, int] = (_TEST_IP, 50000)) -> TestClient:
    async def echo(request):
        body = await request.body()
        return JSONResponse(
            {"jwt": getattr(request.state, "jwt_token", ""), "body_len": len(body)}
        )

    app = Starlette(routes=[Route("/api/v1/xmla", echo, methods=["POST"])])
    app.add_middleware(BasicAuthMiddleware)
    return TestClient(app, client=peer)


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    credential_cache._reset_for_tests()
    # Fresh governor with a low failure threshold so the throttle is reachable
    # inside a short test. Concurrency cap disabled (0) — only the failed-auth
    # window is under test here.
    gov = JdbcConnectionGovernor(
        max_conn_per_ip=0, max_auth_failures=3, auth_failure_window_seconds=60
    )
    monkeypatch.setattr(auth_basic, "get_governor", lambda: gov)
    yield gov
    credential_cache._reset_for_tests()


def test_repeated_failed_xmla_logins_are_throttled(monkeypatch, _reset_state):
    """After N failed password logins the XMLA path is throttled identically to
    JDBC, and the throttled attempt does NOT reach the upstream login relay."""
    metric = "tessallite_rate_limit_rejections_total"
    before = REGISTRY.get_sample_value(metric)
    gov = _reset_state
    key = _throttle_key(_TEST_IP, "attacker")
    forwarded_addresses = []

    async def _reject(username, password, *, client_ip):
        forwarded_addresses.append(client_ip)
        _reject_401()

    monkeypatch.setattr(auth_basic, "login_discover", _reject)
    client = _build_client()

    # Three genuine wrong-password attempts (each varies the password so the
    # credential cache never short-circuits the login exchange).
    for i in range(3):
        resp = client.post(
            "/api/v1/xmla", content=_SOAP_NO_CATALOG, headers=_basic("attacker", f"guess{i}")
        )
        assert resp.status_code == 401
    assert forwarded_addresses == [_TEST_IP] * 3
    assert gov.is_throttled(key) is True
    assert REGISTRY.get_sample_value(metric) == before

    # The fourth attempt is refused by the throttle BEFORE the relay is hit.
    resp = client.post(
        "/api/v1/xmla", content=_SOAP_NO_CATALOG, headers=_basic("attacker", "guess3")
    )
    assert resp.status_code == 429
    assert REGISTRY.get_sample_value(metric) == before + 1
    assert resp.headers.get("Retry-After")
    assert forwarded_addresses == [_TEST_IP] * 3


def test_success_clears_identity_window(monkeypatch, _reset_state):
    """A successful login clears THIS identity's failure window so a legitimate
    user who mistyped is not locked out. Failing to clear (a revert of
    record_auth_success) would leave 4 in-window failures >= threshold 3 and
    throttle the user — this test catches that."""
    gov = _reset_state
    key = _throttle_key(_TEST_IP, "user")
    outcome = {"reject": True}
    forwarded_addresses = []

    async def _login(username, password, *, client_ip):
        forwarded_addresses.append(client_ip)
        if outcome["reject"]:
            _reject_401()
        return "jwt-ok"

    monkeypatch.setattr(auth_basic, "login_discover", _login)
    client = _build_client()

    # Two failures — below the threshold of 3.
    for i in range(2):
        resp = client.post(
            "/api/v1/xmla", content=_SOAP_NO_CATALOG, headers=_basic("user", f"typo{i}")
        )
        assert resp.status_code == 401
    assert gov.is_throttled(key) is False
    assert forwarded_addresses == [_TEST_IP] * 2

    # Correct password now — succeeds AND clears the window.
    outcome["reject"] = False
    resp = client.post(
        "/api/v1/xmla", content=_SOAP_NO_CATALOG, headers=_basic("user", "correct")
    )
    assert resp.status_code == 200
    assert resp.json()["jwt"] == "jwt-ok"
    assert gov.is_throttled(key) is False

    # Two MORE failures after the clear: only 2 in-window (< 3), so still not
    # throttled. Without the success-clear there would be 4 in-window (>= 3) and
    # this assertion would fail.
    outcome["reject"] = True
    for i in range(2):
        resp = client.post(
            "/api/v1/xmla", content=_SOAP_NO_CATALOG, headers=_basic("user", f"typo{i+2}")
        )
        assert resp.status_code == 401
    assert gov.is_throttled(key) is False
    assert forwarded_addresses == [_TEST_IP] * 5


def test_one_identity_does_not_throttle_or_clear_another(monkeypatch, _reset_state):
    """Behind the reverse proxy every client shares one IP. The identity-keyed
    throttle must isolate accounts: guessing account A must not lock out or reset
    account B."""
    gov = _reset_state
    forwarded_addresses = []

    async def _reject(username, password, *, client_ip):
        forwarded_addresses.append(client_ip)
        _reject_401()

    monkeypatch.setattr(auth_basic, "login_discover", _reject)
    client = _build_client()

    # Fully throttle account "alice".
    for i in range(3):
        client.post(
            "/api/v1/xmla", content=_SOAP_NO_CATALOG, headers=_basic("alice", f"g{i}")
        )
    assert gov.is_throttled(_throttle_key(_TEST_IP, "alice")) is True
    # "bob" (same proxy IP) is untouched.
    assert gov.is_throttled(_throttle_key(_TEST_IP, "bob")) is False

    # A successful login for "bob" must NOT clear alice's window.
    async def _ok(username, password, *, client_ip):
        forwarded_addresses.append(client_ip)
        return "jwt-bob"

    monkeypatch.setattr(auth_basic, "login_discover", _ok)
    resp = client.post(
        "/api/v1/xmla", content=_SOAP_NO_CATALOG, headers=_basic("bob", "right")
    )
    assert resp.status_code == 200
    assert gov.is_throttled(_throttle_key(_TEST_IP, "alice")) is True
    assert forwarded_addresses == [_TEST_IP] * 4


def test_operational_fault_does_not_throttle(monkeypatch, _reset_state):
    """A malformed successful upstream response returns 502 without counting a failure."""
    gov = _reset_state
    key = _throttle_key(_TEST_IP, "user")
    forwarded_addresses = []

    async def _missing_cookie(username, password, *, client_ip):
        forwarded_addresses.append(client_ip)
        raise LoginProtocolError("model-service login response missing access_token cookie")

    monkeypatch.setattr(auth_basic, "login_discover", _missing_cookie)
    client = _build_client()
    for i in range(5):
        resp = client.post(
            "/api/v1/xmla", content=_SOAP_NO_CATALOG, headers=_basic("user", f"p{i}")
        )
        assert resp.status_code == 502
    assert forwarded_addresses == [_TEST_IP] * 5
    assert gov.is_throttled(key) is False


def test_throttle_key_bounds_identity_length():
    """A client-supplied username cannot inflate per-key memory: the identity
    component is length-bounded."""
    huge = "a" * 100_000
    key = _throttle_key("1.2.3.4", huge)
    ident = key.split(":", 2)[2]
    assert len(ident) <= 128


def test_governor_caps_tracked_failure_keys():
    """Bug-8143 memory guard: because the XMLA throttle key embeds a
    client-supplied identity, the governor must bound the number of tracked
    failure windows so a high-cardinality flood cannot exhaust memory."""
    ticks = {"t": 0.0}

    def clock():
        ticks["t"] += 1.0
        return ticks["t"]

    gov = JdbcConnectionGovernor(
        max_conn_per_ip=0,
        max_auth_failures=2,
        auth_failure_window_seconds=10_000,  # nothing expires during the test
        max_tracked_keys=5,
        time_fn=clock,
    )
    # Flood 500 distinct attacker-fabricated identities behind one IP.
    for i in range(500):
        gov.record_auth_failure(f"xmla:1.2.3.4:user{i}")
    # Memory stays bounded regardless of attacker cardinality.
    assert len(gov._failures) <= 5


def test_active_block_survives_sustained_flood():
    """An already-throttling identity (at threshold) must NOT be flushed and
    un-blocked by a later high-cardinality flood of single-failure fabricated
    keys: capacity eviction drops sub-threshold buckets first. Without that
    rule the older victim bucket (least recent) would be evicted and the
    attacker's real target would silently un-throttle — this test catches that
    revert."""
    ticks = {"t": 0.0}

    def clock():
        ticks["t"] += 1.0
        return ticks["t"]

    gov = JdbcConnectionGovernor(
        max_conn_per_ip=0,
        max_auth_failures=3,
        auth_failure_window_seconds=10_000,
        max_tracked_keys=10,
        time_fn=clock,
    )
    # Bring the real victim to the throttle threshold FIRST (oldest timestamps).
    vkey = "xmla:1.2.3.4:victim"
    for _ in range(3):
        gov.record_auth_failure(vkey)
    assert gov.is_throttled(vkey) is True

    # Now a sustained flood of single-failure (sub-threshold) fabricated keys,
    # all newer than the victim's failures.
    for i in range(200):
        gov.record_auth_failure(f"xmla:1.2.3.4:flood{i}")

    # Memory bounded AND the victim's block survived the flood.
    assert len(gov._failures) <= 10
    assert gov.is_throttled(vkey) is True


def test_throttle_disabled_when_threshold_is_zero(monkeypatch):
    """A 0 threshold opts the control out entirely (revert-safe by config):
    failures never throttle the XMLA path."""
    credential_cache._reset_for_tests()
    gov = JdbcConnectionGovernor(
        max_conn_per_ip=0, max_auth_failures=0, auth_failure_window_seconds=60
    )
    monkeypatch.setattr(auth_basic, "get_governor", lambda: gov)
    forwarded_addresses = []

    async def _reject(username, password, *, client_ip):
        forwarded_addresses.append(client_ip)
        _reject_401()

    monkeypatch.setattr(auth_basic, "login_discover", _reject)
    client = _build_client()
    for i in range(6):
        resp = client.post(
            "/api/v1/xmla", content=_SOAP_NO_CATALOG, headers=_basic("u", f"g{i}")
        )
        assert resp.status_code == 401  # never 429 — control is opted out
    assert forwarded_addresses == [_TEST_IP] * 6
    credential_cache._reset_for_tests()


def test_identity_throttle_uses_client_address_behind_trusted_proxy(
    monkeypatch, _reset_state,
):
    """Two clients behind one verified proxy keep independent failure windows."""
    gov = _reset_state
    proxy = "192.0.2.1"
    monkeypatch.setattr(auth_basic._settings, "GATEWAY_XMLA_PROXY_HOST", proxy)
    outcome = {"reject": True}
    forwarded_addresses = []

    async def _login(username, password, *, client_ip):
        forwarded_addresses.append(client_ip)
        if outcome["reject"]:
            _reject_401()
        return "jwt-victim"

    monkeypatch.setattr(auth_basic, "login_discover", _login)
    client = _build_client(peer=(proxy, 50000))
    first_client_ip = "198.51.100.7"
    second_client_ip = "203.0.113.9"
    for i in range(3):
        resp = client.post(
            "/api/v1/xmla", content=_SOAP_NO_CATALOG,
            headers={**_basic("victim", f"g{i}"), "X-Forwarded-For": first_client_ip},
        )
        assert resp.status_code == 401
    assert gov.is_throttled(_throttle_key(first_client_ip, "victim")) is True
    resp = client.post(
        "/api/v1/xmla", content=_SOAP_NO_CATALOG,
        headers={**_basic("victim", "g3"), "X-Forwarded-For": first_client_ip},
    )
    assert resp.status_code == 429

    # The real user, from another client behind the same proxy, still logs in.
    outcome["reject"] = False
    resp = client.post(
        "/api/v1/xmla", content=_SOAP_NO_CATALOG,
        headers={**_basic("victim", "right"), "X-Forwarded-For": second_client_ip},
    )
    assert resp.status_code == 200
    assert resp.json()["jwt"] == "jwt-victim"
    assert forwarded_addresses == [first_client_ip] * 3 + [second_client_ip]
