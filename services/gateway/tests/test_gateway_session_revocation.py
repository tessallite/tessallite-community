"""Gateway-level session revocation enforcement tests (Bug-7322 gateway half).

Verifies that the gateway rejects JWTs for deactivated users, demoted users,
and tokens with stale ``token_version`` claims by calling model-service's
``/api/v1/auth/users/me`` endpoint upstream.  The model-service side runs
``_validate_regular_session`` which checks is_active, role, token_version.

These tests exercise ``verify_jwt_token`` (signature/expiry) and
``validate_session_upstream`` (session-revocation) independently, then test
the combined flow via the gateway auth path.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from jose import jwt

from shared.auth.pat_session import PAT_ACCESS_REVISION_HEADER
from shared.config.settings import get_settings

from src.auth.base import (
    SessionTokenExpired,
    TokenPayload,
    validate_session_upstream,
    verify_jwt_token,
)

pytestmark = pytest.mark.unit

_ACCOUNT_ID = "2cef7279-0641-4406-9676-8d93ccc8b7b3"
_OTHER_ACCOUNT_ID = "c1e1df79-c624-49bc-88fb-40828379852d"
_OWNER = ("acme", _ACCOUNT_ID)


@pytest.mark.asyncio
async def test_tenant_xmla_path_refuses_a_token_from_another_tenant(monkeypatch, tmp_path):
    from starlette.requests import Request
    from src.dax import session_store, xmla_server

    monkeypatch.setenv("XMLA_SESSION_CACHE_PATH", str(tmp_path / "sessions.json"))
    session_store._reset_for_tests()
    token = _mint_jwt(tenant_id="tenant-a")
    body = b"<Envelope><Body><Discover/></Body></Envelope>"
    request = Request({"type": "http", "method": "POST", "path": "/xmla/tenant-b",
                       "query_string": b"", "headers": [], "scheme": "https",
                       "server": ("gateway", 8080)})
    request._body = body
    checked = AsyncMock()
    monkeypatch.setattr(xmla_server, "validate_session_upstream", checked)
    try:
        answer = await xmla_server._handle_xmla_request("tenant-b", "", token, body, request)
        assert answer.status_code == 403
        checked.assert_not_awaited()
    finally:
        session_store._reset_for_tests()

settings = get_settings()


@pytest.mark.asyncio
@pytest.mark.parametrize("headers,status", [
    ({PAT_ACCESS_REVISION_HEADER: "updated"}, 401),
    ({}, 503),
])
async def test_xmla_refuses_cached_pat_session_when_directory_access_cannot_be_reused(
    monkeypatch, tmp_path, headers, status,
):
    from starlette.requests import Request
    from src.auth import base
    from src.dax import session_store, xmla_server

    monkeypatch.setenv("XMLA_SESSION_CACHE_PATH", str(tmp_path / "sessions.json"))
    session_store._reset_for_tests()
    sid = "pat-session"
    token = _mint_jwt(pat_session=True, pat_access_revision="original")
    await session_store.put(sid, token, principal=_OWNER)
    body = (f'<Envelope xmlns:x="urn:schemas-microsoft-com:xml-analysis"><Header>'
            f'<x:Session SessionId="{sid}"/></Header><Body><Discover/></Body></Envelope>').encode()
    request = Request({"type": "http", "method": "POST", "path": "/xmla/acme",
                       "query_string": b"", "headers": [], "scheme": "https",
                       "server": ("gateway", 8080)})
    upstream = AsyncMock(return_value=httpx.Response(200, headers=headers))
    monkeypatch.setattr(base.httpx.AsyncClient, "get", upstream)
    monkeypatch.setattr(xmla_server, "validate_session_upstream", validate_session_upstream)
    try:
        answer = await xmla_server._handle_xmla_request("acme", "", "", body, request)
        assert answer.status_code == status
        assert await session_store.get(sid) == (token if status == 503 else None)
    finally:
        session_store._reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["ssas", "tenant"])
@pytest.mark.parametrize("subject, tenant, account_id, status", [
    ("renamed@example.com", "acme", _ACCOUNT_ID, 200),
    ("user@example.com", "acme", _OTHER_ACCOUNT_ID, 403),
    ("user@example.com", "other-tenant", _ACCOUNT_ID, 403),
    ("user@example.com", "acme", None, 401),
])
async def test_xmla_session_refresh_preserves_only_its_authenticated_principal(
    monkeypatch, tmp_path, subject, tenant, account_id, status, entry,
):
    """Guards Bug-11310.d, Bug-13688 and Bug-17986."""
    from starlette.requests import Request
    from src.dax import session_store, xmla_server

    monkeypatch.setenv("XMLA_SESSION_CACHE_PATH", str(tmp_path / "sessions.json"))
    session_store._reset_for_tests()
    sid = "owned-refresh-session"
    old = _mint_jwt()
    new = _mint_jwt(sub=subject, tenant_id=tenant, account_id=account_id, token_version=2)
    checked = AsyncMock()
    monkeypatch.setattr(xmla_server, "validate_session_upstream", checked)
    resolve = AsyncMock(return_value=None)
    monkeypatch.setattr(xmla_server, "_resolve_tenant_from_catalog", resolve)
    body = (f'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            f'xmlns:x="urn:schemas-microsoft-com:xml-analysis"><s:Header>'
            f'<x:Session SessionId="{sid}"/></s:Header><s:Body>'
            '<x:Execute><x:Command><x:Statement/></x:Command></x:Execute>'
            '</s:Body></s:Envelope>').encode()
    async def send(token, tenant_id, username):
        request = Request({"type": "http", "method": "POST", "path": "/xmla/",
                           "query_string": b"", "headers": [], "scheme": "https",
                           "server": ("gateway", 8080),
                           "state": {"jwt_token": token, "username": username}})
        request._body = body
        if entry == "ssas":
            return await xmla_server.xmla_server_endpoint.__wrapped__(request)
        return await xmla_server._handle_xmla_request(tenant_id, username, token, body, request)

    try:
        assert (await send(old, "acme", "user@example.com")).status_code == 200
        definitions = {
            "session_cubes": {"private": {"declaration": "only"}},
            "calculated_members": {"modely": [{"name": "[Measures].[Net]", "definition": " AS 1"}]},
        }
        for key, value in definitions.items():
            assert await session_store.set_state(sid, key, value)
        checked.reset_mock()
        resolve.reset_mock()

        answer = await send(new, tenant, subject)
        assert answer.status_code == status, answer.body
        assert await session_store.get(sid) == (new if status == 200 else old)
        for key, value in definitions.items():
            assert await session_store.get_state(sid, key) == value
        checked.assert_awaited_once_with(new)
        if status == 403:
            assert b"new connection" in answer.body
        if status != 200:
            resolve.assert_not_awaited()
    finally:
        session_store._reset_for_tests()


@pytest.mark.asyncio
async def test_catalog_discovery_begin_session_preserves_the_other_session_at_quota(
    monkeypatch, tmp_path,
):
    """Guards Bug-14160: one BeginSession takes one slot, including catalog discovery."""
    from defusedxml import ElementTree
    from starlette.requests import Request
    from src.dax import session_store, xmla_server

    monkeypatch.setenv("XMLA_SESSION_CACHE_PATH", str(tmp_path / "sessions.json"))
    monkeypatch.setattr(session_store, "_sessions_per_user_limit", lambda: 2)
    monkeypatch.setattr(xmla_server, "validate_session_upstream", AsyncMock())
    now = time.time()
    monkeypatch.setattr(session_store, "time", SimpleNamespace(time=lambda: now))

    async def discover(_method, _tenant, _token, _url, session_id):
        return xmla_server._soap_response("<DiscoverResponse/>", session_id=session_id)

    monkeypatch.setattr(xmla_server, "_handle_discover", discover)
    session_store._reset_for_tests()
    token = _mint_jwt()
    request = Request({"type": "http", "method": "POST", "path": "/xmla/",
                       "query_string": b"", "headers": [], "scheme": "https",
                       "server": ("gateway", 8080), "state": {"jwt_token": token}})
    request._body = (
        b"<Envelope><Header><BeginSession/></Header><Body><Discover>"
        b"<Properties><PropertyList><Catalog>modely</Catalog></PropertyList></Properties>"
        b"</Discover></Body></Envelope>"
    )
    try:
        await session_store.put("existing-session", token, principal=_OWNER)
        declarations = {"private": "declaration"}
        await session_store.set_state("existing-session", "session_cubes", declarations)
        now += 1

        answer = await xmla_server.xmla_server_endpoint.__wrapped__(request)

        assert answer.status_code == 200, answer.body
        root = ElementTree.fromstring(answer.body)
        session_id = next(el.get("SessionId") for el in root.iter() if el.tag.endswith("Session"))
        assert session_id != "existing-session"
        assert await session_store.contains(session_id)
        assert await session_store.get_state("existing-session", "session_cubes") == declarations
    finally:
        session_store._reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["ssas", "tenant"])
@pytest.mark.parametrize("credential", ["same", "other", "cached"])
@pytest.mark.parametrize("command", [
    "<x:Execute><x:Command><x:Statement/></x:Command></x:Execute>", "",
], ids=["execute", "header_only"])
async def test_explicit_session_close_discards_only_its_principals_private_state(
    monkeypatch, tmp_path, entry, credential, command,
):
    """An authenticated EndSession must remove the existing declarations, also
    when its body carries no XMLA method (Bug-18014)."""
    from starlette.requests import Request
    from src.dax import session_store, xmla_server

    monkeypatch.setenv("XMLA_SESSION_CACHE_PATH", str(tmp_path / "sessions.json"))
    session_store._reset_for_tests()
    sid, other = "owned-end-session", "other-live-session"
    original = _mint_jwt()
    same_principal = credential != "other"
    presented = original if credential == "same" else "" if credential == "cached" else _mint_jwt(
        sub="other@example.com", account_id=_OTHER_ACCOUNT_ID,
    )
    await session_store.put(sid, original, principal=_OWNER)
    await session_store.set_state(sid, "session_cubes", {"private": "declaration"})
    await session_store.put(other, original, principal=_OWNER)
    checked = AsyncMock()
    monkeypatch.setattr(xmla_server, "validate_session_upstream", checked)
    body = (f'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            f'xmlns:x="urn:schemas-microsoft-com:xml-analysis"><s:Header>'
            f'<x:EndSession SessionId="{sid}"/></s:Header><s:Body>'
            f'{command}</s:Body></s:Envelope>').encode()
    request = Request({"type": "http", "method": "POST", "path": "/xmla/",
                       "query_string": b"", "headers": [], "scheme": "https",
                       "server": ("gateway", 8080), "state": {"jwt_token": presented}})
    request._body = body
    try:
        answer = (await xmla_server.xmla_server_endpoint.__wrapped__(request) if entry == "ssas"
                  else await xmla_server._handle_xmla_request("acme", "", presented, body, request))
        assert answer.status_code == (200 if same_principal else 403), answer.body
        if same_principal:
            # The ended session is not named in the reply; echoing it made
            # Excel drop the server's message of the refusal before it.
            assert b"Session SessionId" not in answer.body
        assert await session_store.contains(sid) is (not same_principal)
        assert await session_store.get_state(sid, "session_cubes") == (None if same_principal else {"private": "declaration"})
        assert await session_store.contains(other)
        checked.assert_awaited_once_with(presented or original)
    finally:
        session_store._reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["ssas", "tenant"])
@pytest.mark.parametrize("refusal", ["expired", "revoked"])
@pytest.mark.parametrize("legacy_recovery", [False, True])
async def test_a_refused_session_token_ends_only_the_sign_in(
    monkeypatch, tmp_path, entry, refusal, legacy_recovery,
):
    """Guards Bug-13688: when the token a session holds expires or is revoked,
    the request is refused and the token dropped, but the session keeps its
    owner and the calculated members and private views defined in it. Only the
    owner's next sign-in on the same SessionId resumes them, including sessions
    recovered from a file that stored ownership in the signed token alone."""
    from cryptography.fernet import Fernet
    from starlette.requests import Request
    from src.dax import session_store, xmla_server

    path = tmp_path / "sessions.json"
    monkeypatch.setenv("XMLA_SESSION_CACHE_PATH", str(path))
    session_store._reset_for_tests()
    sid = "renewed-session"
    stored = _mint_jwt(expire_minutes=-1 if refusal == "expired" else 60)
    state = {"modely": [{"name": "[Measures].[Net]", "definition": " AS 1"}]}
    if legacy_recovery:
        fernet = Fernet(Fernet.generate_key())
        monkeypatch.setattr(session_store, "_get_fernet", lambda: fernet)
        data = {sid: {
            "token": stored,
            "last_used_at": time.time(),
            "state": {"calculated_members": state},
        }}
        path.write_bytes(fernet.encrypt(json.dumps(data).encode()))
    else:
        await session_store.put(sid, stored, principal=_OWNER)
        await session_store.set_state(sid, "calculated_members", state)
    checked = AsyncMock(side_effect=ValueError("Session has been revoked") if refusal == "revoked" else None)
    monkeypatch.setattr(xmla_server, "validate_session_upstream", checked)
    monkeypatch.setattr(xmla_server, "_resolve_tenant_from_catalog", AsyncMock(return_value=None))
    body = (f'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            f'xmlns:x="urn:schemas-microsoft-com:xml-analysis"><s:Header>'
            f'<x:Session SessionId="{sid}"/></s:Header><s:Body>'
            '<x:Execute><x:Command><x:Statement/></x:Command></x:Execute>'
            '</s:Body></s:Envelope>').encode()

    async def send(token: str):
        request = Request({"type": "http", "method": "POST", "path": "/xmla/",
                           "query_string": b"", "headers": [], "scheme": "https",
                           "server": ("gateway", 8080), "state": {"jwt_token": token}})
        request._body = body
        if entry == "ssas":
            return await xmla_server.xmla_server_endpoint.__wrapped__(request)
        return await xmla_server._handle_xmla_request("acme", "", token, body, request)

    try:
        assert (await send("")).status_code == 401             # the session's own token
        assert await session_store.get(sid) is None
        assert (await send("")).status_code == 401             # stays signed out
        checked.side_effect = None
        assert (await send(_mint_jwt(sub="user@example.com", account_id=_OTHER_ACCOUNT_ID))).status_code == 403
        renewed = _mint_jwt(sub="renamed@example.com", token_version=1)
        assert (await send(renewed)).status_code == 200, entry
        assert await session_store.get(sid) == renewed
        assert (await send(_mint_jwt(expire_minutes=-1))).status_code == 401
        assert await session_store.get(sid) == renewed
        assert await session_store.get_state(sid, "calculated_members") == state
    finally:
        session_store._reset_for_tests()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _mint_jwt(
    sub: str = "user@example.com",
    tenant_id: str = "acme",
    role: str = "member",
    token_version: int = 0,
    expire_minutes: int = 60,
    account_id: str | None = _ACCOUNT_ID,
    **extra_claims: object,
) -> str:
    """Mint a test JWT with the same secret/algorithm as the gateway."""
    now = datetime.now(timezone.utc)
    payload: dict = {
        "sub": sub,
        "tenant_id": tenant_id,
        "iat": now,
        "exp": now + timedelta(minutes=expire_minutes),
        "role": role,
        "token_version": token_version,
        **extra_claims,
    }
    if account_id is not None:
        payload["account_id"] = account_id
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def _mock_upstream_response(status_code: int, json_data: dict | None = None):
    """Create a mock httpx.Response for the model-service call."""
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.json.return_value = json_data or {}
    return resp


@pytest.mark.asyncio
@pytest.mark.parametrize("path, method, outcome, status", [
    ("/xmla", "GET", "current", 200),
    ("/xmla", "POST", "replaced", 200),
    ("/xmla/acme", "GET", "replaced", 200),
    ("/xmla/acme", "GET", "unavailable", 503),
    ("/xmla/acme", "GET", "invalid-password", 401),
    ("/xmla/acme", "POST", "rejected-fresh-token", 401),
])
async def test_xmla_basic_rechecks_cached_password_sessions(monkeypatch, path, method, outcome, status):
    """A rejected cached session permits a fresh credential exchange (Bug-15436)."""
    import base64

    from fastapi import FastAPI, Response

    from src.auth import base
    from src.dax import auth_basic, credential_cache, xmla_server

    email, password = "xmla-reconnect@example.com", "current-password"
    scope = "acme" if path == "/xmla/acme" else ""
    cached, fresh = (_mint_jwt(sub=email, token_version=version) for version in (1, 2))
    check_status = {cached: 200 if outcome == "current" else 401, fresh: 200}
    if outcome == "unavailable":
        check_status[cached] = 503
    if outcome == "rejected-fresh-token":
        check_status[fresh] = 401
    checks = []

    async def session_authority(_client, _url, *, headers):
        token = headers["Authorization"].removeprefix("Bearer ")
        checks.append(token)
        return httpx.Response(check_status[token], headers={"Retry-After": "7"})

    async def exchange(*credentials, **kwargs):
        assert credentials == ((scope, email, password) if scope else (email, password))
        if outcome == "invalid-password":
            raise httpx.HTTPStatusError(
                "Invalid credentials", request=httpx.Request("POST", "http://model-service/login"),
                response=httpx.Response(401),
            )
        return fresh

    async def discover(_method, tenant, token, *_args):
        assert (tenant, token) == ("acme", fresh)
        return Response("Catalogue response")

    login = AsyncMock(side_effect=exchange)
    monkeypatch.setattr(auth_basic, "login_for_token", login)
    monkeypatch.setattr(auth_basic, "login_discover", login)
    monkeypatch.setattr(base.httpx.AsyncClient, "get", session_authority)
    monkeypatch.setattr(xmla_server, "validate_session_upstream", base.validate_session_upstream)
    monkeypatch.setattr(xmla_server, "_handle_discover", discover)

    app = FastAPI()
    app.include_router(xmla_server.router, prefix="/api/v1")
    app.add_middleware(auth_basic.BasicAuthMiddleware)
    basic = base64.b64encode(f"{email}:{password}".encode()).decode()
    credential_cache.put(email, password, cached, scope=scope)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway",
        ) as client:
            request = {"headers": {"Authorization": f"Basic {basic}"}}
            if method == "POST":
                request["content"] = "<Envelope><Body><Discover/></Body></Envelope>"
            response = await client.request(method, f"/api/v1{path}", **request)
        assert response.status_code == status
        if status == 503:
            assert response.headers["Retry-After"] == "7"
        if method == "POST" and status == 200:
            assert response.text == "Catalogue response"
        assert checks == ([cached, fresh] if outcome in ("replaced", "rejected-fresh-token") else [cached])
        assert login.await_count == (0 if outcome in ("current", "unavailable") else 1)
    finally:
        credential_cache.invalidate(email, scope=scope)


# ---------------------------------------------------------------------------
# verify_jwt_token: basic signature/expiry validation (unchanged)
# ---------------------------------------------------------------------------

class TestVerifyJwtToken:
    def test_valid_token_accepted(self):
        token = _mint_jwt()
        payload = verify_jwt_token(token)
        assert payload.sub == "user@example.com"
        assert payload.tenant_id == "acme"
        assert payload.extra.get("role") == "member"
        assert payload.extra.get("token_version") == 0

    def test_expired_token_rejected(self):
        token = _mint_jwt(expire_minutes=-1)
        with pytest.raises(SessionTokenExpired, match="Session has expired"):
            verify_jwt_token(token)

    def test_missing_sub_rejected(self):
        now = datetime.now(timezone.utc)
        payload = {
            "tenant_id": "acme",
            "exp": now + timedelta(minutes=60),
        }
        token = jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
        with pytest.raises(ValueError, match="JWT missing 'sub' claim"):
            verify_jwt_token(token)

    def test_tampered_signature_rejected(self):
        token = _mint_jwt()
        # Tamper with the last character
        tampered = token[:-1] + ("A" if token[-1] != "A" else "B")
        with pytest.raises(ValueError, match="Invalid JWT"):
            verify_jwt_token(tampered)

    def test_token_version_carried_in_extra(self):
        token = _mint_jwt(token_version=5)
        payload = verify_jwt_token(token)
        assert payload.extra["token_version"] == 5


# ---------------------------------------------------------------------------
# validate_session_upstream: model-service re-validation
# ---------------------------------------------------------------------------

class TestValidateSessionUpstream:
    @pytest.mark.asyncio
    async def test_active_session_accepted(self):
        """Model-service returns 200 -> session is valid."""
        token = _mint_jwt()
        mock_resp = _mock_upstream_response(200, {"email": "user@example.com"})
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("src.auth.base.httpx.AsyncClient", return_value=mock_client):
            # Should NOT raise
            await validate_session_upstream(token)

    @pytest.mark.asyncio
    async def test_deactivated_user_rejected(self):
        """Model-service returns 401 (user deactivated) -> session revoked."""
        token = _mint_jwt()
        mock_resp = _mock_upstream_response(401)
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("src.auth.base.httpx.AsyncClient", return_value=mock_client):
            with pytest.raises(ValueError, match="Session has been revoked"):
                await validate_session_upstream(token)

    @pytest.mark.asyncio
    async def test_stale_token_version_rejected(self):
        """Model-service returns 401 because token_version is stale."""
        # The token carries version 0, but model-service has bumped to 1
        # (password reset). _validate_regular_session in model-service
        # rejects the token and returns 401.
        token = _mint_jwt(token_version=0)
        mock_resp = _mock_upstream_response(401)
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("src.auth.base.httpx.AsyncClient", return_value=mock_client):
            with pytest.raises(ValueError, match="Session has been revoked"):
                await validate_session_upstream(token)

    @pytest.mark.asyncio
    async def test_demoted_user_rejected(self):
        """Model-service returns 401 because role was demoted."""
        token = _mint_jwt(role="tenant_admin")
        mock_resp = _mock_upstream_response(401)
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("src.auth.base.httpx.AsyncClient", return_value=mock_client):
            with pytest.raises(ValueError, match="Session has been revoked"):
                await validate_session_upstream(token)

    @pytest.mark.asyncio
    async def test_model_service_unreachable_fails_closed(self):
        """If model-service is down, reject the token (fail-closed)."""
        token = _mint_jwt()
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(side_effect=httpx.ConnectError("Connection refused"))
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("src.auth.base.httpx.AsyncClient", return_value=mock_client):
            with pytest.raises(ValueError, match="Session validation unavailable"):
                await validate_session_upstream(token)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("refusal, reason", [(403, "rejected"), (401, "revoked")])
    async def test_disabled_tenant_is_refused_after_successful_validation(self, refusal, reason):
        """A refused token also leaves the sign-in cache: after the tenant is
        enabled again, Excel's next request signs in afresh instead of being
        refused with the closed session for the rest of the cache lifetime."""
        from src.dax import credential_cache

        token = _mint_jwt()
        credential_cache._reset_for_tests()
        credential_cache.put("user@example.com", "pw", token)
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get.side_effect = [_mock_upstream_response(200), _mock_upstream_response(refusal)]
        mock_client.__aenter__.return_value = mock_client

        try:
            with patch("src.auth.base.httpx.AsyncClient", return_value=mock_client):
                await validate_session_upstream(token)
                assert credential_cache.get("user@example.com", "pw") == token
                with pytest.raises(ValueError, match=f"Session has been {reason}"):
                    await validate_session_upstream(token)
            assert credential_cache.get("user@example.com", "pw") is None
        finally:
            credential_cache._reset_for_tests()

    @pytest.mark.asyncio
    async def test_rejected_token_not_cached(self):
        """A rejected token is not cached -- every attempt re-validates."""
        token = _mint_jwt()
        mock_resp_401 = _mock_upstream_response(401)
        mock_resp_200 = _mock_upstream_response(200, {"email": "user@example.com"})

        mock_client_reject = AsyncMock(spec=httpx.AsyncClient)
        mock_client_reject.get = AsyncMock(return_value=mock_resp_401)
        mock_client_reject.__aenter__ = AsyncMock(return_value=mock_client_reject)
        mock_client_reject.__aexit__ = AsyncMock(return_value=False)

        mock_client_accept = AsyncMock(spec=httpx.AsyncClient)
        mock_client_accept.get = AsyncMock(return_value=mock_resp_200)
        mock_client_accept.__aenter__ = AsyncMock(return_value=mock_client_accept)
        mock_client_accept.__aexit__ = AsyncMock(return_value=False)

        # First call: rejected
        with patch("src.auth.base.httpx.AsyncClient", return_value=mock_client_reject):
            with pytest.raises(ValueError, match="revoked"):
                await validate_session_upstream(token)

        # Second call with a new mock returning 200: should re-validate
        with patch("src.auth.base.httpx.AsyncClient", return_value=mock_client_accept):
            await validate_session_upstream(token)

    @pytest.mark.asyncio
    async def test_server_error_fails_closed(self):
        """A 500 from model-service rejects the token (fail-closed)."""
        token = _mint_jwt()
        mock_resp = _mock_upstream_response(500)
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("src.auth.base.httpx.AsyncClient", return_value=mock_client):
            with pytest.raises(ValueError, match="Session validation failed"):
                await validate_session_upstream(token)

    @pytest.mark.asyncio
    async def test_valid_active_token_works(self):
        """A valid, active token with matching token_version is accepted."""
        token = _mint_jwt(token_version=3)
        mock_resp = _mock_upstream_response(200, {
            "email": "user@example.com",
            "role": "member",
            "is_active": True,
            "token_version": 3,
        })
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("src.auth.base.httpx.AsyncClient", return_value=mock_client):
            # Should NOT raise
            await validate_session_upstream(token)

    @pytest.mark.asyncio
    async def test_calls_correct_endpoint(self):
        """validate_session_upstream calls GET /api/v1/auth/users/me."""
        token = _mint_jwt()
        mock_resp = _mock_upstream_response(200, {"email": "user@example.com"})
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("src.auth.base.httpx.AsyncClient", return_value=mock_client):
            await validate_session_upstream(token)

        call_args = mock_client.get.call_args
        url = call_args[0][0] if call_args[0] else call_args[1].get("url", "")
        assert "/api/v1/auth/users/me" in url
        headers = call_args[1].get("headers", {}) if len(call_args) > 1 else call_args[0][1] if len(call_args[0]) > 1 else {}
        assert f"Bearer {token}" in headers.get("Authorization", "")

    @pytest.mark.asyncio
    async def test_deleted_user_404_rejected(self):
        """A 404 from /users/me (user deleted) is rejected fail-closed."""
        token = _mint_jwt()
        mock_resp = _mock_upstream_response(404)
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("src.auth.base.httpx.AsyncClient", return_value=mock_client):
            with pytest.raises(ValueError, match="Session validation failed"):
                await validate_session_upstream(token)

    @pytest.mark.asyncio
    async def test_redirect_302_rejected(self):
        """A 302 redirect (proxy misconfiguration) must not be treated as
        a successful validation.  Only an explicit 200 is accepted."""
        token = _mint_jwt()
        mock_resp = _mock_upstream_response(302)
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("src.auth.base.httpx.AsyncClient", return_value=mock_client):
            with pytest.raises(ValueError, match="Session validation failed"):
                await validate_session_upstream(token)

    @pytest.mark.asyncio
    async def test_redirect_301_rejected(self):
        """A 301 redirect is rejected fail-closed."""
        token = _mint_jwt()
        mock_resp = _mock_upstream_response(301)
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("src.auth.base.httpx.AsyncClient", return_value=mock_client):
            with pytest.raises(ValueError, match="Session validation failed"):
                await validate_session_upstream(token)
