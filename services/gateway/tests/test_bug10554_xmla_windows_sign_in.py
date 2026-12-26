"""XMLA Windows sign-in at the gateway (Bug-10554).

The gateway offers Negotiate and NTLM only when the deployment switches them
on, relays each leg to the model service (faked here), keeps the NTLM
handshake for the connection between legs, and answers a Windows attempt that
cannot succeed with the Basic challenge alone.
"""
from __future__ import annotations

import base64
import json
import time
from xml.etree import ElementTree

import pytest
import httpx
from jose import jwt
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from src.dax import auth_basic, session_store, windows_auth, xmla_server
from src.dax.auth_basic import BasicAuthMiddleware
from shared.config.settings import get_settings
from src.router_client import WindowsLoginResult

_SOAP = (
    '<Envelope><Body><Discover><Properties><PropertyList>'
    '<Catalog>acme__sales__orders</Catalog>{extra}'
    '</PropertyList></Properties></Discover></Body></Envelope>'
)


def _client() -> TestClient:
    async def echo(request):
        return JSONResponse({"jwt": getattr(request.state, "jwt_token", "")})

    app = Starlette(routes=[
        Route("/xmla", echo, methods=["POST"]),
        Route("/xmla/{tenant_slug}", echo, methods=["POST"]),
    ])
    app.add_middleware(BasicAuthMiddleware)
    return TestClient(app)


@pytest.fixture
def relay(monkeypatch):
    windows_auth._reset_for_tests()
    calls: list[dict] = []
    answers: list[WindowsLoginResult] = []

    async def login_windows(**kwargs):
        calls.append(kwargs)
        return answers.pop(0)

    monkeypatch.setattr(auth_basic, "login_windows", login_windows)
    monkeypatch.setattr(windows_auth, "enabled", lambda: True)
    return calls, answers


def _challenges(resp) -> list[str]:
    return resp.headers.get_list("www-authenticate")


def test_basic_only_when_switched_off(monkeypatch):
    monkeypatch.setattr(windows_auth, "enabled", lambda: False)
    resp = _client().post("/xmla", content=_SOAP.format(extra=""))
    assert resp.status_code == 401
    assert _challenges(resp) == ['Basic realm="Analysis Services"']


def test_negotiate_offered_before_basic_when_on(relay):
    resp = _client().post("/xmla", content=_SOAP.format(extra=""))
    assert resp.status_code == 401
    assert _challenges(resp) == ["Negotiate", "NTLM", 'Basic realm="Analysis Services"']


def test_ntlm_two_legs_on_one_connection(relay):
    calls, answers = relay
    answers.append(WindowsLoginResult(challenge="Q0hBTExFTkdF", handshake="sealed-1"))
    answers.append(WindowsLoginResult(jwt="jwt-ana"))
    client = _client()
    client.app.state.tls_server_endpoint = "server-owned-public-digest"

    first = client.post("/xmla", headers={"Authorization": "Negotiate TlRMTVNTUAAB"})
    assert first.status_code == 401
    assert _challenges(first) == ["Negotiate Q0hBTExFTkdF"]
    assert calls[0]["handshake"] is None

    second = client.post(
        "/xmla", content=_SOAP.format(extra=""),
        headers={
            "Authorization": "Negotiate TlRMTVNTUAAD",
            "X-Tls-Server-Endpoint": "attacker-supplied",
        },
    )
    assert second.status_code == 200
    assert second.json() == {"jwt": "jwt-ana"}
    assert calls[1]["handshake"] == "sealed-1"
    assert calls[1]["tenant_hint"] == "acme"
    assert calls[1]["tenant_authority"] == "acme"
    assert calls[1]["token"] == "TlRMTVNTUAAD"
    assert calls[1]["tls_server_endpoint"] == "server-owned-public-digest"


def test_kerberos_mutual_token_is_returned(relay):
    _calls, answers = relay
    answers.append(WindowsLoginResult(jwt="jwt-ana", negotiate_token="bXV0dWFs"))
    resp = _client().post(
        "/xmla", content=_SOAP.format(extra=""), headers={"Authorization": "Negotiate YIIkerb"},
    )
    assert resp.status_code == 200
    assert _challenges(resp) == ["Negotiate bXV0dWFs"]


def test_refused_windows_attempt_falls_back_to_basic(relay):
    _calls, answers = relay
    answers.append(WindowsLoginResult(user="ana@example.com"))
    resp = _client().post(
        "/xmla", content=_SOAP.format(extra=""), headers={"Authorization": "NTLM TlRMTVNTUAAD"},
    )
    assert resp.status_code == 401
    assert _challenges(resp) == ['Basic realm="Analysis Services"']


def test_effective_user_name_is_relayed_for_the_model_service_to_check(relay):
    calls, answers = relay
    answers.append(WindowsLoginResult(jwt="jwt-bob"))
    _client().post(
        "/xmla",
        content=_SOAP.format(extra="<EffectiveUserName>bob@corp.example</EffectiveUserName>"),
        headers={"Authorization": "Negotiate YIIkerb"},
    )
    assert calls[0]["effective_user_name"] == "bob@corp.example"


def test_windows_tenant_path_takes_priority_over_soap_catalog(relay):
    calls, answers = relay
    answers.append(WindowsLoginResult(jwt="jwt-ana"))
    response = _client().post(
        "/xmla/acme", content=_SOAP.format(extra="").replace("acme__sales__orders", "other__sales__orders"),
        headers={"Authorization": "Negotiate YIIkerb"},
    )
    assert response.status_code == 200
    assert calls[0]["tenant_hint"] == "other"
    assert calls[0]["tenant_authority"] == "acme"


@pytest.mark.asyncio
async def test_windows_relay_sends_path_authority_separately_from_catalogue_hint(monkeypatch):
    from src import router_client

    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        return httpx.Response(401, json={"user": ""})

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(
        router_client.httpx, "AsyncClient",
        lambda **_kwargs: real_client(transport=transport),
    )
    result = await router_client.login_windows(
        token="token", handshake=None, tenant_hint="other",
        tenant_authority="acme", effective_user_name="", client_ip="testclient",
    )
    assert result.jwt is None
    assert len(sent) == 1
    assert sent[0]["tenant_id"] == "other"
    assert sent[0]["tenant_authority"] == "acme"


def test_effective_user_name_refused_with_basic(monkeypatch):
    monkeypatch.setattr(windows_auth, "enabled", lambda: False)
    raw = base64.b64encode(b"ana@example.com:pw").decode()
    resp = _client().post(
        "/xmla",
        content=_SOAP.format(extra="<EffectiveUserName>bob@corp.example</EffectiveUserName>"),
        headers={"Authorization": f"Basic {raw}"},
    )
    assert resp.status_code == 403


def test_negotiate_ignored_when_switched_off(monkeypatch):
    monkeypatch.setattr(windows_auth, "enabled", lambda: False)

    async def must_not_relay(**_kwargs):  # pragma: no cover - failure path
        raise AssertionError("relayed while switched off")

    monkeypatch.setattr(auth_basic, "login_windows", must_not_relay)
    resp = _client().post("/xmla", headers={"Authorization": "Negotiate TlRMTVNTUAAB"})
    assert resp.status_code == 401
    assert _challenges(resp) == ['Basic realm="Analysis Services"']


def test_effective_user_name_refused_on_a_resumed_session(monkeypatch):
    """Review C-4: a request with only a Session header ran as the session's owner."""
    monkeypatch.setattr(windows_auth, "enabled", lambda: True)
    body = (
        '<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Header>'
        '<Session xmlns="urn:schemas-microsoft-com:xml-analysis" SessionId="abc"/></Header>'
        '<Body><Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command><Statement/>'
        '</Command><Properties><PropertyList><EffectiveUserName>bob@corp.example</EffectiveUserName>'
        '</PropertyList></Properties></Execute></Body></Envelope>'
    )
    resp = _client().post("/xmla", content=body)
    assert resp.status_code == 403


@pytest.mark.parametrize("endpoint", ["server", "tenant"])
def test_verified_windows_delegation_is_bound_to_its_xmla_session(relay, monkeypatch, tmp_path, endpoint):
    monkeypatch.setenv("XMLA_SESSION_CACHE_PATH", str(tmp_path / "sessions.json"))
    session_store._reset_for_tests()
    _calls, answers = relay
    settings = get_settings()
    token = jwt.encode(
        {
            "sub": "bob@corp.example",
            "tenant_id": "acme",
            "account_id": "c1e1df79-c624-49bc-88fb-40828379852d",
            "exp": int(time.time()) + 3600,
        },
        settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM,
    )
    answers.append(WindowsLoginResult(jwt=token))

    async def _valid(_token):
        return None

    async def _discover(_method, _tenant, _token, _url, session_id):
        return xmla_server._soap_response("<DiscoverResponse/>", session_id=session_id)

    monkeypatch.setattr(xmla_server, "validate_session_upstream", _valid)
    monkeypatch.setattr(xmla_server, "_handle_discover", _discover)

    async def handle(request):
        if endpoint == "server":
            return await xmla_server.xmla_server_endpoint.__wrapped__(request)
        return await xmla_server._handle_xmla_request(
            "acme", "", getattr(request.state, "jwt_token", ""), await request.body(), request,
        )

    path = "/xmla" if endpoint == "server" else "/xmla/acme"
    app = Starlette(routes=[Route(path, handle, methods=["POST"])])
    app.add_middleware(BasicAuthMiddleware)
    delegated = "<EffectiveUserName>bob@corp.example</EffectiveUserName>"
    begin = (
        '<Envelope><Header><BeginSession/></Header><Body><Discover>'
        f'<Properties><PropertyList>{delegated}</PropertyList></Properties>'
        '</Discover></Body></Envelope>'
    )
    try:
        with TestClient(app) as client:
            first = client.post(
                path, content=begin,
                headers={"Authorization": "Negotiate YIIkerb"},
            )
            assert first.status_code == 200
            root = ElementTree.fromstring(first.content)
            session_id = next(el.get("SessionId") for el in root.iter() if el.tag.endswith("Session"))

            def followup(identity):
                body = (
                    f'<Envelope><Header><Session SessionId="{session_id}"/></Header>'
                    '<Body><Discover><Properties><PropertyList>'
                    f'<EffectiveUserName>{identity}</EffectiveUserName>'
                    '</PropertyList></Properties></Discover></Body></Envelope>'
                )
                return client.post(path, content=body)

            resumed = followup("bob@corp.example")
            assert resumed.status_code == 200, resumed.text
            assert followup("mallory@corp.example").status_code == 403
    finally:
        session_store._reset_for_tests()
