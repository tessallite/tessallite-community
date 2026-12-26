"""Live authority checks at the JDBC connection and wire-message boundaries."""
from __future__ import annotations

import asyncio
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from shared.auth.pat_session import PAT_ACCESS_REVISION_HEADER
from src.auth.base import SessionValidationUnavailable, TokenPayload
from src.dax import credential_cache
from src.jdbc import protocol as proto
from src.jdbc import server as jdbc
from src.jdbc.server import PGWireServer, SessionRevokedError
from test_gateway_session_revocation import _mint_jwt

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Wire / IO helpers (mirrors test_bug_6056_describe_single_execution.py)
# ---------------------------------------------------------------------------


def _fe(type_char: str, payload: bytes = b"") -> bytes:
    return type_char.encode() + struct.pack("!I", len(payload) + 4) + payload


def _query_msg(sql: str) -> bytes:
    return _fe("Q", sql.encode() + b"\x00")


def _parse_msg(sql: str, stmt: str = "") -> bytes:
    payload = stmt.encode() + b"\x00" + sql.encode() + b"\x00" + struct.pack("!H", 0)
    return _fe("P", payload)


def _bind_zero_param_msg() -> bytes:
    payload = (
        b"\x00" + b"\x00"
        + struct.pack("!H", 0)
        + struct.pack("!H", 0)
        + struct.pack("!H", 0)
    )
    return _fe("B", payload)


def _execute_msg() -> bytes:
    return _fe("E", b"\x00" + struct.pack("!I", 0))


def _sync_msg() -> bytes:
    return _fe("S")


def _terminate_msg() -> bytes:
    return _fe("X")


class _CollectWriter:
    """Minimal asyncio.StreamWriter stand-in that records emitted bytes."""

    def __init__(self) -> None:
        self.buf = bytearray()

    def write(self, data: bytes) -> None:
        self.buf.extend(data)

    async def drain(self) -> None:
        return None


def _reader_for(*messages: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    for msg in messages:
        reader.feed_data(msg)
    reader.feed_eof()
    return reader


def _make_authed_server() -> PGWireServer:
    """A server already past the handshake with a live token and no catalogue,
    so user queries reach the router dispatch path (and thus revalidation)."""
    server = PGWireServer()
    server._jwt_token = "ey.fake.jwt"
    server._tenant_slug = "acme"
    server._catalogue = None
    server._resolve_model_id_and_variant = lambda _sql, **_kw: ("model-1", False, None)  # type: ignore
    return server


def _stub_router(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Stub execute_query so a routed query returns a fixed result without a
    live source. Returns a mutable counter of router dispatches."""
    calls = [0]

    async def _fake_execute_query(**kwargs):
        calls[0] += 1
        return {"columns": [("id", "int4")], "rows": [["1"]], "route_type": "source"}

    # execute_query is called inside _run_cancellable; both paths import it into
    # the server module namespace.
    monkeypatch.setattr("src.jdbc.server.execute_query", _fake_execute_query)
    return calls


# ---------------------------------------------------------------------------
# Extended-protocol query path (_execute_for_extended)
# ---------------------------------------------------------------------------


class TestExtendedPathRevalidation:
    @pytest.mark.asyncio
    async def test_revoked_session_fails_closed_and_closes(self):
        """A revoked session mid-connection: the extended path emits SQLSTATE
        28000 and raises SessionRevokedError so handle_client closes the socket."""
        server = _make_authed_server()

        async def _revoked(token):
            raise ValueError("Session has been revoked")

        with patch("src.jdbc.server.execute_query", new=AsyncMock()) as exec_q, \
                patch("src.jdbc.server.validate_session_upstream", new=_revoked):
            reader = _reader_for(
                _parse_msg("SELECT amount FROM sales"),
                _bind_zero_param_msg(),
                _execute_msg(),
                _sync_msg(),
                _terminate_msg(),
            )
            writer = _CollectWriter()

            with pytest.raises(SessionRevokedError):
                await server._query_loop(reader, writer)

            # Fail CLOSED: 28000 reported to the client, router never invoked.
            assert b"28000" in writer.buf
            exec_q.assert_not_called()

    @pytest.mark.asyncio
    async def test_valid_session_dispatches_query(self, monkeypatch):
        """A still-valid session passes revalidation and the
        query is dispatched to the router exactly once."""
        server = _make_authed_server()
        calls = _stub_router(monkeypatch)

        async def _ok(token):
            return None

        monkeypatch.setattr("src.jdbc.server.validate_session_upstream", _ok)
        reader = _reader_for(
            _parse_msg("SELECT amount FROM sales"),
            _bind_zero_param_msg(),
            _execute_msg(),
            _sync_msg(),
            _terminate_msg(),
        )
        await server._query_loop(reader, _CollectWriter())

        assert calls[0] == 1, f"router dispatched {calls[0]} times, expected 1"

    @pytest.mark.no_session_passthrough
    async def test_pat_cursor_refuses_buffered_rows_after_directory_access_changes(self, monkeypatch):
        server = _make_authed_server()
        server._jwt_token = _mint_jwt(pat_session=True, pat_access_revision="verified-access")
        revision = "verified-access"

        def session_check(request):
            assert request.headers["Authorization"] == f"Bearer {server._jwt_token}"
            return httpx.Response(200, headers={PAT_ACCESS_REVISION_HEADER: revision})

        def authority_client(**kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(session_check), **kwargs)

        monkeypatch.setattr("src.auth.base.httpx", SimpleNamespace(AsyncClient=authority_client, Timeout=httpx.Timeout))
        monkeypatch.setattr("src.jdbc.server.execute_query", AsyncMock(return_value={
            "columns": [("region", "text")], "rows": [["public"], ["private"]], "route_type": "source",
        }))
        reader = _reader_for(
            _parse_msg("SELECT region FROM sales"),
            _bind_zero_param_msg(),
            _fe("E", b"\x00" + struct.pack("!I", 1)),
            _execute_msg(),
        )

        class CursorWriter(_CollectWriter):
            async def drain(self):
                nonlocal revision
                if self.buf.endswith(proto.portal_suspended()):
                    revision = "no-directory-access"

        writer = CursorWriter()
        with pytest.raises(SessionRevokedError):
            await server._query_loop(reader, writer)
        assert proto.portal_suspended() in writer.buf
        assert b"public" in writer.buf
        assert b"private" not in writer.buf
        assert b"28000" in writer.buf

    @pytest.mark.asyncio
    async def test_buffered_portal_cannot_deliver_more_rows_after_disable(self):
        server = _make_authed_server()
        server._execute_for_extended = AsyncMock(return_value=([("value", 23)], [["1"], ["2"]], None))
        writer = _CollectWriter()

        async def authority(token):
            if proto.portal_suspended() in writer.buf:
                raise ValueError("Session has been rejected")

        with patch("src.jdbc.server.validate_session_upstream", new=authority):
            reader = _reader_for(
                _parse_msg("SELECT 1"),
                _bind_zero_param_msg(),
                _fe("E", b"\x00" + struct.pack("!I", 1)),
                _execute_msg(),
                _sync_msg(),
            )
            with pytest.raises(SessionRevokedError):
                await server._query_loop(reader, writer)

        assert proto.portal_suspended() in writer.buf
        assert b"28000" in writer.buf
        assert proto.data_row(["2"]) not in writer.buf


# ---------------------------------------------------------------------------
# Simple-protocol query path (_handle_user_query)
# ---------------------------------------------------------------------------


class TestSimplePathRevalidation:
    @pytest.mark.asyncio
    async def test_revoked_session_fails_closed_and_closes(self):
        server = _make_authed_server()

        async def _revoked(token):
            raise ValueError("Session has been revoked")

        with patch("src.jdbc.server.execute_query", new=AsyncMock()) as exec_q, \
                patch("src.jdbc.server.validate_session_upstream", new=_revoked):
            writer = _CollectWriter()

            with pytest.raises(SessionRevokedError):
                await server._query_loop(_reader_for(_query_msg("SELECT amount FROM sales"), _terminate_msg()), writer)

            assert b"28000" in writer.buf
            exec_q.assert_not_called()

    @pytest.mark.asyncio
    async def test_valid_session_dispatches_query(self, monkeypatch):
        server = _make_authed_server()
        calls = _stub_router(monkeypatch)

        async def _ok(token):
            return None

        monkeypatch.setattr("src.jdbc.server.validate_session_upstream", _ok)
        reader = _reader_for(_query_msg("SELECT amount FROM sales"), _terminate_msg())
        await server._query_loop(reader, _CollectWriter())

        assert calls[0] == 1, f"router dispatched {calls[0]} times, expected 1"


# ---------------------------------------------------------------------------
# _revalidate_session guard behavior
# ---------------------------------------------------------------------------


class TestRevalidateSessionGuard:
    @pytest.mark.asyncio
    async def test_no_token_is_noop(self):
        """With no token, the guard is a no-op (the caller's own 28000 guard
        handles the unauthenticated case)."""
        server = PGWireServer()
        server._jwt_token = ""
        called = [0]

        async def _count(token):
            called[0] += 1

        with patch("src.jdbc.server.validate_session_upstream", new=_count):
            await server._revalidate_session()  # must not raise, must not call

        assert called[0] == 0

    @pytest.mark.asyncio
    async def test_valueerror_becomes_session_revoked(self):
        server = _make_authed_server()

        async def _revoked(token):
            raise ValueError("token_version stale")

        with patch("src.jdbc.server.validate_session_upstream", new=_revoked):
            with pytest.raises(SessionRevokedError):
                await server._revalidate_session()


# ---------------------------------------------------------------------------
# Password-login auth branch (Gap 1)
# ---------------------------------------------------------------------------


class TestPasswordLoginBranchValidatesUpstream:
    def _governor(self):
        gov = MagicMock()
        gov.is_throttled.return_value = False
        gov.record_auth_success = MagicMock()
        gov.record_auth_failure = MagicMock()
        return gov

    @pytest.mark.asyncio
    async def test_password_login_revoked_session_denied(self):
        """A password login whose session is revoked upstream must be denied
        (returns False) even though model-service issued the JWT."""
        server = PGWireServer()
        gov = self._governor()

        async def _revoked(token):
            raise ValueError("Session has been revoked")

        with patch("src.jdbc.server.get_governor", return_value=gov), \
                patch("src.jdbc.server.proto.read_password_message",
                      new=AsyncMock(return_value="s3cret")), \
                patch("src.jdbc.server.login_for_token",
                      new=AsyncMock(return_value="issued.jwt.token")), \
                patch("src.jdbc.server.verify_jwt_token",
                      return_value=TokenPayload(sub="u@acme", tenant_id="acme", exp=0, extra={})), \
                patch("src.jdbc.server.validate_session_upstream", new=_revoked):
            writer = _CollectWriter()
            ok = await server._authenticate(
                {"database": "acme", "user": "u@acme"},
                _reader_for(),
                writer,
            )

        assert ok is False, "revoked session must not authenticate"
        gov.record_auth_success.assert_not_called()
        gov.record_auth_failure.assert_called_once()
        assert server._jwt_token == "", "revoked JWT must be cleared"

    @pytest.mark.asyncio
    async def test_password_login_valid_session_accepted(self):
        """A password login whose session is valid upstream authenticates."""
        server = PGWireServer()
        gov = self._governor()

        async def _ok(token):
            return None

        with patch("src.jdbc.server.get_governor", return_value=gov), \
                patch("src.jdbc.server.proto.read_password_message",
                      new=AsyncMock(return_value="s3cret")), \
                patch("src.jdbc.server.login_for_token",
                      new=AsyncMock(return_value="issued.jwt.token")), \
                patch("src.jdbc.server.verify_jwt_token",
                      return_value=TokenPayload(sub="u@acme", tenant_id="acme", exp=0, extra={})), \
                patch("src.jdbc.server.validate_session_upstream", new=_ok):
            writer = _CollectWriter()
            ok = await server._authenticate(
                {"database": "acme", "user": "u@acme"},
                _reader_for(),
                writer,
            )

        assert ok is True, "valid session must authenticate"
        gov.record_auth_success.assert_called_once()
        assert server._jwt_token == "issued.jwt.token"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome, expected_sqlstate", [
        ("current", None),
        ("replaced", None),
        ("invalid-password", b"28000"),
        ("rejected-fresh-token", b"28000"),
        ("unavailable", b"08006"),
        ("malformed", b"08006"),
        ("wrong-tenant", b"08006"),
        ("concurrent-replacement", b"28000"),
    ])
    async def test_jdbc_password_reconnect_rechecks_cached_sessions(
        self, monkeypatch, outcome, expected_sqlstate,
    ):
        """A stale cached JWT never decides the reconnect result."""
        email, password, tenant = "reconnecting@example.com", "current-password", "acme"
        cached = _mint_jwt(sub=email, token_version=1)
        fresh = _mint_jwt(sub=email, token_version=2)
        credential_cache.put(email, password, cached, scope=tenant)
        server = PGWireServer()
        gov = self._governor()
        monkeypatch.setattr(jdbc, "get_governor", lambda: gov)

        checked = []

        async def validate(token):
            checked.append(token)
            if outcome == "concurrent-replacement":
                credential_cache.put(email, password, fresh, scope=tenant)
            if outcome == "unavailable":
                raise SessionValidationUnavailable()
            if (token == cached and outcome != "current") or outcome == "rejected-fresh-token":
                raise ValueError("session revoked")

        async def exchange(*args, **kwargs):
            if outcome == "malformed":
                return "invalid"
            if outcome == "wrong-tenant":
                return _mint_jwt(sub=email, tenant_id="other")
            if outcome in ("invalid-password", "concurrent-replacement"):
                raise httpx.HTTPStatusError(
                    "Invalid credentials", request=httpx.Request("POST", "http://model-service/login"),
                    response=httpx.Response(401),
                )
            return fresh

        login = AsyncMock(side_effect=exchange)
        monkeypatch.setattr(jdbc, "login_for_token", login)
        monkeypatch.setattr(jdbc, "validate_session_upstream", validate)
        writer = _CollectWriter()
        try:
            admitted = await server._authenticate(
                {"database": tenant, "user": email},
                _reader_for(_fe("p", password.encode() + b"\x00")),
                writer,
            )
            assert admitted == (expected_sqlstate is None)
            if expected_sqlstate is not None:
                assert b"C" + expected_sqlstate + b"\x00" in writer.buf
            key = (server._peer_ip, credential_cache.account_key(email, tenant))
            if expected_sqlstate == b"28000":
                gov.record_auth_failure.assert_called_once_with(key)
            else:
                gov.record_auth_failure.assert_not_called()
            if admitted:
                gov.record_auth_success.assert_called_once_with(key)
            else:
                gov.record_auth_success.assert_not_called()
            assert server._session_user == (email if admitted else "")
            assert checked == ([cached, fresh] if outcome in ("replaced", "rejected-fresh-token") else [cached])
            expected_token = {
                "concurrent-replacement": fresh,
                "current": cached, "replaced": fresh, "unavailable": cached,
            }.get(outcome)
            assert server._jwt_token == (expected_token if admitted else "")
            assert credential_cache.get(email, password, scope=tenant) == expected_token
            if outcome in ("current", "unavailable"):
                login.assert_not_awaited()
            else:
                login.assert_awaited_once_with(tenant, email, password, client_ip=server._peer_ip)
        finally:
            credential_cache.invalidate(email, scope=tenant)


@pytest.mark.asyncio
@pytest.mark.no_session_passthrough
@pytest.mark.parametrize("wire_message", [_query_msg("SELECT 1"), _parse_msg("SELECT 1")])
@pytest.mark.parametrize("authority", [
    AsyncMock(return_value=httpx.Response(401)),
    AsyncMock(return_value=httpx.Response(503)),
    AsyncMock(side_effect=httpx.ConnectError("session authority down")),
], ids=["rejected", "unavailable", "unreachable"])
async def test_expired_connection_closes_before_answering_a_statement(monkeypatch, wire_message, authority):
    """Guard the expiry reason and refusal on a pooled connection, whatever
    the session authority answers or whether it answers at all (Bug-13679,
    Bug-17962)."""
    server = _make_authed_server()
    server._jwt_token = _mint_jwt(expire_minutes=-1)
    monkeypatch.setattr(httpx.AsyncClient, "get", authority)
    writer = _CollectWriter()

    with pytest.raises(SessionRevokedError):
        await server._query_loop(_reader_for(wire_message), writer)

    assert bytes(writer.buf).startswith(b"E")
    assert b"C28000\x00" in writer.buf
    assert b"Session has expired" in writer.buf
    assert len(writer.buf) == 1 + struct.unpack_from("!I", writer.buf, 1)[0]


@pytest.mark.asyncio
@pytest.mark.no_session_passthrough
@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize("status", [204, 400, 422])
async def test_session_authority_fault_does_not_spend_sign_in_allowance(monkeypatch, direct, status):
    """Guard service-fault responses for unexpected session-check statuses (Bug-14433)."""
    from src.jdbc.throttle import JdbcConnectionGovernor

    token = _mint_jwt(sub="fault-test@example.com")
    governor = JdbcConnectionGovernor(max_auth_failures=1)
    monkeypatch.setattr("src.jdbc.server.get_governor", lambda: governor)
    monkeypatch.setattr("src.jdbc.server.login_for_token", AsyncMock(return_value=token))
    authority = AsyncMock(side_effect=[httpx.Response(status), httpx.Response(200)])
    monkeypatch.setattr(httpx.AsyncClient, "get", authority)
    params = {"database": "acme", "user": "fault-test@example.com"}
    password = token if direct else "pw"
    password_message = _fe("p", password.encode() + b"\x00")
    writer = _CollectWriter()
    try:
        assert not await PGWireServer()._authenticate(params, _reader_for(password_message), writer)
        assert b"C08006\x00" in writer.buf
        assert b"C28000\x00" not in writer.buf

        assert await PGWireServer()._authenticate(params, _reader_for(password_message), _CollectWriter())
    finally:
        credential_cache.invalidate(params["user"], scope="acme")


@pytest.mark.asyncio
async def test_expired_cached_password_session_signs_in_again(monkeypatch):
    """Guard fresh sign-in when a pooled connection is reopened (Bug-13679)."""
    email, password = "pool-test@example.com", "pw"
    expired = _mint_jwt(sub=email, expire_minutes=-1)
    current = _mint_jwt(sub=email)
    credential_cache.put(email, password, expired, scope="acme")
    login = AsyncMock(return_value=current)
    monkeypatch.setattr("src.jdbc.server.login_for_token", login)
    checked = AsyncMock()
    monkeypatch.setattr("src.jdbc.server.validate_session_upstream", checked)
    server = PGWireServer()
    try:
        assert await server._authenticate(
            {"database": "acme", "user": email},
            _reader_for(_fe("p", b"pw\x00")), _CollectWriter(),
        )
        login.assert_awaited_once_with("acme", email, password, client_ip=server._peer_ip)
        checked.assert_awaited_once_with(current)
        assert credential_cache.get(email, password, scope="acme") == current
    finally:
        credential_cache.invalidate(email, scope="acme")
