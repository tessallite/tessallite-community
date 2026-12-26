"""XMLA Windows sign-in endpoint (Bug-10554).

The tenant databases, directory and Kerberos library are replaced by fakes;
the NTLM exchange is real, driven by the test-only client. The session that
a successful sign-in mints is checked through ``issue_discovered_login``,
which cross-tenant password sign-in shares and its own tests cover.
"""
from __future__ import annotations

import base64
import hashlib
import struct
import types
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.responses import JSONResponse

import src.api.auth_windows as aw
from src.api.auth import UnknownTenantHint
from shared.auth.backend import UserIdentity
from shared.middleware.internal_bypass import internal_request_headers
from shared.security.credential_crypto import decrypt_blob, encrypt_blob
from src.auth import ntlm
from src.auth.kerberos import KerberosRejected, KerberosResult
from src.main import app

from .service_modules import import_service
from .ntlm_client import authenticate_message, negotiate_message
from .result_fakes import FakeResult

pytestmark = pytest.mark.unit

URL = "/api/v1/auth/login/windows"
TOKEN = "tesspat_ab12cd34_s3cret-value"
PASSWORD = "Ana-local-password-1"


@pytest.fixture(autouse=True)
def windows_enabled(monkeypatch):
    state = types.SimpleNamespace(enabled=True)
    monkeypatch.setattr(aw, "system_snapshot_get", lambda key: state.enabled, raising=False)
    return state


@pytest.fixture
async def client():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
    ) as ac:
        yield ac


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _TenantDb:
    def __init__(self, rows, slug="acme"):
        self.rows = rows
        self.slug = slug

    async def execute(self, _stmt):
        return _Rows(self.rows)

    async def commit(self):
        return None


class _TenantSlug(str):
    async def connection(self):
        return None


@pytest.fixture
def world(monkeypatch):
    """One tenant 'acme' with one user and one NTLM-enabled token."""
    state = types.SimpleNamespace(
        fallback=True, issued=[], scans=[], checked_tenants=[], audits=[],
        delegating=[], admitted={"acme"}, tenants=["acme"], passwords=False,
    )
    user = types.SimpleNamespace(
        id=uuid.uuid4(), email="ana@example.com", username="ana", role="viewer", token_version=4,
    )
    pat = types.SimpleNamespace(
        id=uuid.uuid4(),
        ntlm_hash_encrypted=encrypt_blob(ntlm.nt_hash(TOKEN)),
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    state.rows = [(user, pat)]

    async def scan(email, hint, check, *, label, unknown_hint_searches_all=False, password_attempt=None):
        # The cross-tenant search itself is src.api.auth.scan_tenants (tested
        # with login_discover and below); here each tenant's check runs.
        state.scans.append(email)
        tenants = [t for t in state.tenants if t == (hint or "").lower()]
        if not tenants:
            if hint and not unknown_hint_searches_all:
                raise UnknownTenantHint(hint)
            tenants = list(state.tenants)
        matches = []
        for slug in tenants:
            state.checked_tenants.append(slug)
            kind, value = await check(slug, _TenantDb(state.rows, slug))
            if kind == "match":
                matches.append((slug, value))
        return matches

    async def validate_pat_ntlm(db, *, email, verify):
        # The token store (src.auth.pat.validate_pat_ntlm, tested in
        # test_pat_ntlm.py); the NTLM proof over each stored hash is real.
        for user, pat in db.rows:
            if pat.expires_at is not None and pat.expires_at <= datetime.now(timezone.utc):
                continue
            if user.email == email and verify(decrypt_blob(pat.ntlm_hash_encrypted)):
                return user, pat.id
        return None

    async def tenant_db(slug):
        yield _TenantDb(state.rows)

    async def get_setting(key, tenant_session=None):
        return {
            "xmla.windows_auth.ntlm_token_fallback": state.fallback,
            "xmla.windows_auth.delegating_accounts": state.delegating,
        }[key]

    async def issue(request, *, slug, identity, lockout_email, client_ip, audit_detail):
        state.issued.append((slug, identity, audit_detail))
        return JSONResponse({"tenant_id": slug})

    async def admitted(db, identity):
        return True

    async def audit(db, **kwargs):
        state.audits.append(kwargs)

    monkeypatch.setattr(aw, "scan_tenants", scan)
    monkeypatch.setattr(aw, "validate_pat_ntlm", validate_pat_ntlm)
    monkeypatch.setattr(aw, "get_tenant_db", tenant_db)
    async def passwords_enabled(_db):
        return state.passwords

    async def validate_password_ntlm(db, *, email, verify):
        # The password store (src.auth.ntlm_password, tested in
        # test_ntlm_password.py); the NTLM proof over the stored hash is real.
        for user, _pat in db.rows:
            if user.email == email and verify(ntlm.nt_hash(PASSWORD)):
                return user
        return None

    monkeypatch.setattr(aw, "get_setting", get_setting)
    monkeypatch.setattr(aw.ntlm_password, "enabled", passwords_enabled)
    monkeypatch.setattr(aw.ntlm_password, "validate_password_ntlm", validate_password_ntlm)
    monkeypatch.setattr(aw, "issue_discovered_login", issue)
    monkeypatch.setattr(aw, "identity_admitted", admitted)
    monkeypatch.setattr(aw, "audit", audit)
    return state


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


async def _post(client, **body):
    return await client.post(URL, json=body, headers=internal_request_headers())


async def _ntlm_sign_in(client, *, password=TOKEN, user="ana@example.com", client_options=None, **extra):
    negotiate = negotiate_message()
    first = await _post(client, token=_b64(negotiate))
    assert first.status_code == 401
    leg = first.json()
    challenge = base64.b64decode(leg["challenge"])
    message = authenticate_message(
        negotiate, challenge, user=user, domain="", password=password, **(client_options or {}),
    )
    second = await _post(client, token=_b64(message), handshake=leg["handshake"], **extra)
    return second, leg


@pytest.mark.parametrize("password_sign_in", [False, True])
@pytest.mark.parametrize("case,expected", [
    ("valid", 200), ("wrong_binding", 401), ("wrong_target", 401),
    ("missing_context", 401), ("absent_claims", 200), ("malformed_binding", 401),
    ("zero_binding", 200), ("unverified_target", 200),
])
async def test_supplied_ntlm_endpoint_claims_are_verified(
    client, world, monkeypatch, password_sign_in, case, expected,
):
    from shared.config.settings import get_settings
    monkeypatch.setattr(get_settings(), "GATEWAY_XMLA_PUBLIC_URL", "https://xmla.example:8180")
    world.passwords, world.fallback = password_sign_in, not password_sign_in
    digest = hashlib.sha256(b"server certificate").digest()
    application_data = b"tls-server-end-point:" + digest
    binding = hashlib.md5(struct.pack("<5I", 0, 0, 0, 0, len(application_data)) + application_data).digest()
    options = {
        "channel_bindings": binding,
        "target_name": "HTTP/xmla.example",
    }
    if case == "wrong_binding":
        options["channel_bindings"] = b"x" * 16
    elif case == "wrong_target":
        options["target_name"] = "HTTP/other.example"
    elif case == "malformed_binding":
        options["channel_bindings"] = b"x"
    elif case == "absent_claims":
        options = {}
    elif case == "zero_binding":
        options["channel_bindings"] = bytes(16)
    elif case == "unverified_target":
        options.update(target_name="HTTP/unverified.example", unverified_target=True)
    response, _ = await _ntlm_sign_in(
        client, password=PASSWORD if password_sign_in else TOKEN,
        client_options=options,
        tls_server_endpoint=None if case == "missing_context" else _b64(digest),
    )
    assert response.status_code == expected, response.text
    assert len(world.issued) == (expected == 200)


async def test_only_the_gateway_may_call(client, world):
    resp = await client.post(URL, json={"token": _b64(negotiate_message())})
    assert resp.status_code == 403


async def test_disabled_deployment_refuses_even_the_internal_windows_entry(client, world, windows_enabled):
    """Bug-12503: the model-service owner enforces its own deployment switch."""
    windows_enabled.enabled = False
    response = await _post(client, token=_b64(negotiate_message()))
    assert response.status_code == 403
    assert "disabled" in response.json()["detail"].lower()
    assert world.issued == [] and world.scans == []


async def test_ntlm_with_access_token_signs_in(client, world):
    resp, _leg = await _ntlm_sign_in(client)
    assert resp.status_code == 200
    slug, identity, detail = world.issued[0]
    assert slug == "acme"
    assert identity.email == "ana@example.com"
    assert identity.source_backend == "pat"
    assert detail == {"via": "xmla-windows-ntlm"}


async def test_pat_only_refusal_is_not_reported_as_password_failure(client, world):
    resp, _leg = await _ntlm_sign_in(client, password="tesspat_ab12cd34_wrong")
    assert resp.status_code == 401
    assert "challenge" not in resp.json()
    assert world.issued == []
    assert resp.json()["failed_password_attempt"] is False


async def test_tenant_without_the_fallback_refuses(client, world):
    world.fallback = False
    resp, _leg = await _ntlm_sign_in(client)
    assert resp.status_code == 401
    assert world.issued == []


async def test_revoked_or_expired_token_does_not_verify(client, world):
    world.rows[0][1].expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    resp, _leg = await _ntlm_sign_in(client)
    assert resp.status_code == 401


async def test_a_handshake_completes_once(client, world):
    resp, leg = await _ntlm_sign_in(client)
    assert resp.status_code == 200
    negotiate = negotiate_message()
    message = authenticate_message(
        negotiate, base64.b64decode(leg["challenge"]),
        user="ana@example.com", domain="", password=TOKEN,
    )
    replay = await _post(client, token=_b64(message), handshake=leg["handshake"])
    assert replay.status_code == 401
    assert len(world.issued) == 1


async def test_forged_handshake_is_refused(client, world):
    first = await _post(client, token=_b64(negotiate_message()))
    challenge = base64.b64decode(first.json()["challenge"])
    message = authenticate_message(
        negotiate_message(), challenge, user="ana@example.com", domain="", password=TOKEN,
    )
    resp = await _post(client, token=_b64(message), handshake="not-a-sealed-handshake")
    assert resp.status_code == 401
    assert world.issued == []


async def test_effective_user_name_is_refused_over_ntlm(client, world):
    resp, _leg = await _ntlm_sign_in(client, effective_user_name="bob@example.com")
    assert resp.status_code == 401
    assert world.issued == []


def _directory(monkeypatch, entries: dict[str, str]):
    async def lookup(self, principal, home_realm=None):
        email = entries.get(principal)
        if email is None:
            return None
        return UserIdentity(
            email=email, display_name=email, groups=["cn=bi"],
            source_backend="ldap", raw_claims={"ldap_dn": f"cn={email}"},
        )

    monkeypatch.setattr(aw.LdapAuthBackend, "lookup_principal", lookup)


def _kerberos(monkeypatch, principal: str | None, response: bytes | None = b"mutual"):
    async def accept(_token):
        if principal is None:
            raise KerberosRejected("bad ticket")
        return KerberosResult(principal=principal, response_token=response)

    monkeypatch.setattr(aw, "accept_kerberos", accept)


async def test_kerberos_signs_in_the_directory_identity(client, world, monkeypatch):
    _kerberos(monkeypatch, "ana@CORP.EXAMPLE")
    _directory(monkeypatch, {"ana@CORP.EXAMPLE": "ana@example.com"})
    resp = await _post(client, token=_b64(b"\x60\x82kerberos"), tenant_id="acme")
    assert resp.status_code == 200
    assert resp.headers["X-Tessallite-Negotiate"] == _b64(b"mutual")
    slug, identity, detail = world.issued[0]
    assert (slug, identity.email, identity.source_backend) == ("acme", "ana@example.com", "ldap")
    assert detail["principal"] == "ana@CORP.EXAMPLE"


@pytest.mark.parametrize("method", ["ntlm", "kerberos"])
async def test_unknown_authoritative_tenant_refuses_before_session_side_effects(
    client, world, monkeypatch, method,
):
    if method == "ntlm":
        response, _leg = await _ntlm_sign_in(
            client, tenant_id="acme", tenant_authority="missing",
        )
    else:
        _kerberos(monkeypatch, "ana@CORP.EXAMPLE")
        _directory(monkeypatch, {"ana@CORP.EXAMPLE": "ana@example.com"})
        response = await _post(
            client, token=_b64(b"\x60\x82kerberos"),
            tenant_id="acme", tenant_authority="missing",
        )
    assert response.status_code == 401
    assert world.checked_tenants == []
    assert world.issued == []
    assert world.audits == []


@pytest.mark.parametrize("method", ["ntlm", "kerberos"])
async def test_non_admitting_authoritative_tenant_does_not_discover_a_match(
    client, world, monkeypatch, method,
):
    world.tenants = ["acme", "beta"]
    if method == "ntlm":
        original_validate = aw.validate_pat_ntlm

        async def validate_in_acme_only(db, *, email, verify):
            if db.slug == "beta":
                return None
            return await original_validate(db, email=email, verify=verify)

        monkeypatch.setattr(aw, "validate_pat_ntlm", validate_in_acme_only)
        response, _leg = await _ntlm_sign_in(
            client, tenant_id="acme", tenant_authority="beta",
        )
    else:
        _kerberos(monkeypatch, "ana@CORP.EXAMPLE")
        _directory(monkeypatch, {"ana@CORP.EXAMPLE": "ana@example.com"})

        async def admit_acme_only(db, _identity):
            return db.slug == "acme"

        monkeypatch.setattr(aw, "identity_admitted", admit_acme_only)
        response = await _post(
            client, token=_b64(b"\x60\x82kerberos"),
            tenant_id="acme", tenant_authority="beta",
        )
    assert response.status_code == 401
    assert world.checked_tenants == ["beta"]
    assert world.issued == []
    assert world.audits == []


async def test_kerberos_principal_without_directory_entry_is_refused(client, world, monkeypatch):
    _kerberos(monkeypatch, "ghost@CORP.EXAMPLE")
    _directory(monkeypatch, {})
    resp = await _post(client, token=_b64(b"\x60\x82kerberos"))
    assert resp.status_code == 401
    assert world.issued == []


async def test_invalid_ticket_is_refused(client, world, monkeypatch):
    _kerberos(monkeypatch, None)
    resp = await _post(client, token=_b64(b"\x60\x82kerberos"))
    assert resp.status_code == 401


async def test_identity_in_two_tenants_without_hint_is_refused(client, world, monkeypatch):
    world.tenants = ["acme", "beta"]
    _kerberos(monkeypatch, "ana@CORP.EXAMPLE")
    _directory(monkeypatch, {"ana@CORP.EXAMPLE": "ana@example.com"})
    resp = await _post(client, token=_b64(b"\x60\x82kerberos"))
    assert resp.status_code == 401
    assert world.issued == []


async def test_effective_user_name_from_a_delegating_account(client, world, monkeypatch):
    world.delegating = ["SVC-PBIGW@CORP.EXAMPLE"]
    _kerberos(monkeypatch, "svc-pbigw@CORP.EXAMPLE")
    _directory(monkeypatch, {
        "svc-pbigw@CORP.EXAMPLE": "svc@example.com",
        "bob@corp.example": "bob@example.com",
    })
    resp = await _post(
        client, token=_b64(b"\x60\x82kerberos"), effective_user_name="bob@corp.example",
    )
    assert resp.status_code == 200
    _slug, identity, detail = world.issued[0]
    assert identity.email == "bob@example.com"
    assert detail["delegated_by"] == "svc-pbigw@CORP.EXAMPLE"


async def test_a_delegating_account_needs_no_directory_identity(client, world, monkeypatch):
    """Review C-2: the delegating service account is matched against the
    tenant's list only; it needs no Tessallite identity of its own."""
    world.delegating = ["svc-pbigw@CORP.EXAMPLE"]
    _kerberos(monkeypatch, "svc-pbigw@CORP.EXAMPLE")
    _directory(monkeypatch, {"bob@corp.example": "bob@example.com"})
    resp = await _post(
        client, token=_b64(b"\x60\x82kerberos"), effective_user_name="bob@corp.example",
    )
    assert resp.status_code == 200
    _slug, identity, detail = world.issued[0]
    assert identity.email == "bob@example.com"
    assert detail["delegated_by"] == "svc-pbigw@CORP.EXAMPLE"


async def test_the_service_realm_scopes_only_the_kerberos_principal_lookup(client, world, monkeypatch):
    """Review C-1: the caller's own principal is looked up within the
    service's realm; a delegated EffectiveUserName by its full UPN only."""
    realms = []

    async def lookup(self, principal, home_realm=None):
        realms.append((principal, home_realm))
        return UserIdentity(
            email=f"{principal.split('@')[0].lower()}@example.com", display_name=principal,
            groups=["cn=bi"], source_backend="ldap", raw_claims={"ldap_dn": f"cn={principal}"},
        )

    async def accept(_token):
        return KerberosResult(principal=world.principal, response_token=b"mutual", service_realm="CORP.EXAMPLE")

    monkeypatch.setattr(aw.LdapAuthBackend, "lookup_principal", lookup)
    monkeypatch.setattr(aw, "accept_kerberos", accept)
    world.principal = "ana@CORP.EXAMPLE"
    assert (await _post(client, token=_b64(b"\x60\x82kerberos"))).status_code == 200
    world.delegating = ["svc-pbigw@CORP.EXAMPLE"]
    world.principal = "svc-pbigw@CORP.EXAMPLE"
    resp = await _post(client, token=_b64(b"\x60\x82kerberos"), effective_user_name="bob@corp.example")
    assert resp.status_code == 200
    assert realms == [("ana@CORP.EXAMPLE", "CORP.EXAMPLE"), ("bob@corp.example", None)]


async def test_effective_user_name_from_another_account_is_refused(client, world, monkeypatch):
    """Guards Bug-14664: the refusal is audited under the account that tried."""
    world.delegating = ["svc-pbigw@CORP.EXAMPLE"]
    _kerberos(monkeypatch, "ana@CORP.EXAMPLE")
    _directory(monkeypatch, {
        "ana@CORP.EXAMPLE": "ana@example.com",
        "bob@corp.example": "bob@example.com",
    })
    resp = await _post(
        client, token=_b64(b"\x60\x82kerberos"), effective_user_name="bob@corp.example",
    )
    assert resp.status_code == 401
    assert world.issued == []
    refusal = world.audits[0]
    assert refusal["detail"]["reason"] == "effective_user_name_refused"
    # The audit names the account that tried, not the user it impersonated.
    assert refusal["actor_email"] == "ana@CORP.EXAMPLE"
    assert refusal["target_name"] == "bob@example.com"


async def test_catalogue_tenant_narrows_and_unknown_hint_searches_all(monkeypatch):
    """The XMLA catalogue's tenant narrows the shared tenant search; a
    catalogue whose first part is no tenant searches every tenant."""
    import src.api.auth as auth_api

    class _SysDb:
        async def execute(self, _stmt):
            return FakeResult([types.SimpleNamespace(slug="acme"), types.SimpleNamespace(slug="beta")])

    async def system_db():
        yield _SysDb()

    async def tenant_db(slug):
        yield _TenantSlug(slug)

    async def not_locked(_db, _scope, _email, **_kwargs):
        return None

    async def check(slug, _db):
        return "match", slug

    monkeypatch.setattr(auth_api, "get_system_db", system_db)
    monkeypatch.setattr(auth_api, "get_tenant_db", tenant_db)
    monkeypatch.setattr(auth_api, "assert_not_locked", not_locked)
    scan = auth_api.scan_tenants
    assert await scan("a@x", "ACME", check, label="t", unknown_hint_searches_all=True) == [("acme", "acme")]
    assert [m for m, _ in await scan("a@x", "legacy_model", check, label="t",
                                     unknown_hint_searches_all=True)] == ["acme", "beta"]
    assert [m for m, _ in await scan("a@x", None, check, label="t")] == ["acme", "beta"]
    with pytest.raises(auth_api.UnknownTenantHint):
        await scan("a@x", "legacy_model", check, label="t")


@pytest.mark.parametrize("scheme", ["kerberos", "ntlm"])
@pytest.mark.parametrize(("catalogue", "expected"), [
    ("missing__sales__orders", 401),
    ("beta__sales__orders", 401),
    ("legacy_model", 200),
])
async def test_gateway_qualified_catalogue_refuses_before_other_tenant_session(
    client, monkeypatch, scheme, catalogue, expected,
):
    """Qualified tenants refuse cross-tenant sign-in; bare names still discover."""
    import src.api.auth as auth_api
    from starlette.applications import Starlette
    from starlette.routing import Route

    # The gateway's real protocol adapter runs in this process so the test
    # crosses both ASGI boundaries.
    auth_basic, windows_auth, router_client = import_service(
        "gateway",
        "src.dax.auth_basic", "src.dax.windows_auth", "src.router_client",
    )
    WindowsLoginResult = router_client.WindowsLoginResult

    from shared.db.models import SystemTenant

    class SystemDb:
        async def execute(self, stmt):
            if stmt.column_descriptions[0].get("entity") is SystemTenant:
                return FakeResult([types.SimpleNamespace(slug=slug) for slug in ("acme", "beta")])
            return FakeResult([])

        async def commit(self):
            return None

    async def system_db():
        yield SystemDb()

    async def tenant_db(slug):
        yield _TenantSlug(slug)

    async def not_locked(_db, _scope, _email, **_kwargs):
        return None

    issued = []

    async def issue(_request, **kwargs):
        issued.append(kwargs["slug"])
        return JSONResponse({"tenant_id": kwargs["slug"]})

    async def admitted(_db, _identity):
        return _db == "acme"

    async def ntlm_setting(_key, tenant_session=None):
        return True

    async def password_disabled(_db):
        return False

    async def valid_token(_db, *, email, verify):
        if _db == "acme":
            user = types.SimpleNamespace(id=uuid.uuid4(), email=email, username="ana", role="viewer")
            return user, uuid.uuid4()
        return None

    async def lookup(_self, _principal, **_kwargs):
        return UserIdentity(email="ana@example.com", groups=[], source_backend="ldap", raw_claims={})

    async def accept(_raw):
        return KerberosResult(principal="ana@CORP.EXAMPLE", response_token=b"", service_realm="CORP.EXAMPLE")

    monkeypatch.setattr(auth_api, "get_system_db", system_db)
    monkeypatch.setattr(auth_api, "get_tenant_db", tenant_db)
    monkeypatch.setattr(auth_api, "assert_not_locked", not_locked)
    monkeypatch.setattr(aw, "issue_discovered_login", issue)
    monkeypatch.setattr(aw, "identity_admitted", admitted)
    monkeypatch.setattr(aw, "get_setting", ntlm_setting)
    monkeypatch.setattr(aw.ntlm_password, "enabled", password_disabled)
    monkeypatch.setattr(aw, "validate_pat_ntlm", valid_token)
    monkeypatch.setattr(aw.LdapAuthBackend, "lookup_principal", lookup)
    monkeypatch.setattr(aw, "accept_kerberos", accept)
    monkeypatch.setattr(windows_auth, "enabled", lambda: True)
    windows_auth._reset_for_tests()

    async def relay(**kwargs):
        result = await _post(client, **{
            "token": kwargs["token"], "handshake": kwargs["handshake"],
            "tenant_id": kwargs["tenant_hint"],
            "tenant_authority": kwargs["tenant_authority"],
            "effective_user_name": kwargs["effective_user_name"],
            "client_ip": kwargs["client_ip"],
        })
        data = result.json()
        return WindowsLoginResult(
            challenge=data.get("challenge"), handshake=data.get("handshake"),
            user=data.get("user", ""),
            jwt="issued" if result.status_code == 200 else None,
        )

    monkeypatch.setattr(auth_basic, "login_windows", relay)

    async def echo(request):
        return JSONResponse({"jwt": getattr(request.state, "jwt_token", "")})

    gateway = Starlette(routes=[Route("/xmla", echo, methods=["POST"])])
    gateway.add_middleware(auth_basic.BasicAuthMiddleware)
    catalog = (
        "<Envelope><Body><Discover><Properties><PropertyList>"
        f"<Catalog>{catalogue}</Catalog>"
        "</PropertyList></Properties></Discover></Body></Envelope>"
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url="http://gateway") as gateway_client:
        if scheme == "kerberos":
            response = await gateway_client.post(
                "/xmla", content=catalog,
                headers={"Authorization": f"Negotiate {_b64(bytes((0x60, 0x82)) + b'kerberos')}"},
            )
        else:
            negotiate = negotiate_message()
            first = await gateway_client.post(
                "/xmla", content=catalog,
                headers={"Authorization": f"NTLM {_b64(negotiate)}"},
            )
            assert first.status_code == 401
            challenge = base64.b64decode(first.headers["www-authenticate"].split(" ", 1)[1])
            message = authenticate_message(negotiate, challenge, user="ana@example.com", domain="", password=TOKEN)
            response = await gateway_client.post(
                "/xmla", content=catalog,
                headers={"Authorization": f"NTLM {_b64(message)}"},
            )

    assert response.status_code == expected
    if expected == 401:
        assert response.headers["www-authenticate"] == 'Basic realm="Analysis Services"'
        assert issued == []
    else:
        assert issued == ["acme"]


async def test_a_tenant_outage_answers_unavailable_without_counting_a_failure(monkeypatch):
    """Review C-6: the Windows paths share discovery's outage rule (Bug-11227)."""
    import src.api.auth as auth_api
    from fastapi import HTTPException

    class _SysDb:
        async def execute(self, _stmt):
            return FakeResult([types.SimpleNamespace(slug="acme")])

    async def system_db():
        yield _SysDb()

    async def tenant_db(slug):
        raise RuntimeError("tenant database down")
        yield  # pragma: no cover

    async def not_locked(_db, _scope, _email):
        return None

    failures = []

    async def record_failure(_db, scope, email):
        failures.append(email)

    async def check(slug, _db):
        return "match", slug

    monkeypatch.setattr(auth_api, "get_system_db", system_db)
    monkeypatch.setattr(auth_api, "get_tenant_db", tenant_db)
    monkeypatch.setattr(auth_api, "assert_not_locked", not_locked)
    monkeypatch.setattr(auth_api, "record_login_failure", record_failure)
    with pytest.raises(HTTPException) as refused:
        await auth_api.scan_tenants("a@x", None, check, label="t", unknown_hint_searches_all=True)
    assert refused.value.status_code == 503
    assert failures == []


@pytest.mark.parametrize(("password_check", "counted"), [(True, ["a@x"]), (False, [])])
async def test_scan_counts_a_password_rejection_during_partial_outage(monkeypatch, password_check, counted):
    import src.api.auth as auth_api
    from fastapi import HTTPException

    class _SysDb:
        async def commit(self):
            return None

        async def execute(self, _stmt):
            return FakeResult([types.SimpleNamespace(slug="acme"), types.SimpleNamespace(slug="beta")])

    async def system_db():
        yield _SysDb()

    async def tenant_db(slug):
        if slug == "beta":
            raise RuntimeError("tenant database down")
        yield _TenantSlug(slug)

    async def not_locked(_db, _scope, _email, **_kwargs):
        return None

    failures = []

    async def record_failure(_db, _scope, email, **_kwargs):
        failures.append(email)

    async def check(_slug, _db):
        return "rejected", None

    monkeypatch.setattr(auth_api, "get_system_db", system_db)
    monkeypatch.setattr(auth_api, "get_tenant_db", tenant_db)
    monkeypatch.setattr(auth_api, "assert_not_locked", not_locked)
    monkeypatch.setattr(auth_api, "record_login_failure", record_failure)
    request = types.SimpleNamespace(state=types.SimpleNamespace()) if password_check else None
    with pytest.raises(HTTPException) as refused:
        await auth_api.scan_tenants("a@x", None, check, label="t", password_attempt=request)
    assert refused.value.status_code == 503
    assert failures == counted


async def test_a_local_password_signs_in_when_the_tenant_accepts_it(client, world):
    """Owner ruling (Bug-12522): DAX Studio and Power BI Desktop outside the
    domain sign in over NTLM with the account's password."""
    world.fallback, world.passwords = False, True
    resp, _leg = await _ntlm_sign_in(client, password=PASSWORD)
    assert resp.status_code == 200
    _slug, identity, detail = world.issued[0]
    assert (identity.email, identity.source_backend) == ("ana@example.com", "local")
    assert identity.local_password_token_version == 4
    assert detail == {"via": "xmla-windows-ntlm"}


async def test_a_password_is_refused_while_the_tenant_does_not_accept_it(client, world):
    resp, _leg = await _ntlm_sign_in(client, password=PASSWORD)
    assert resp.status_code == 401
    assert world.issued == []


async def test_a_token_still_signs_in_when_passwords_are_accepted(client, world):
    world.passwords = True
    resp, _leg = await _ntlm_sign_in(client)
    assert resp.status_code == 200
    assert world.issued[0][1].source_backend == "pat"
