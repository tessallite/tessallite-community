"""Unit tests for the LDAP auth backend using mocked ldap3."""
from __future__ import annotations

from unittest.mock import MagicMock, patch
import pytest


@pytest.fixture
def ldap_settings(monkeypatch):
    monkeypatch.setenv("LDAP_URL", "ldap://test.example.com")
    monkeypatch.setenv("LDAP_BIND_DN", "cn=svc,dc=test")
    monkeypatch.setenv("LDAP_BIND_PASSWORD", "svc-pw")
    monkeypatch.setenv("LDAP_USER_SEARCH_BASE", "ou=users,dc=test")
    monkeypatch.setenv("LDAP_USER_SEARCH_FILTER", "(mail={email})")
    monkeypatch.setenv("LDAP_GROUP_SEARCH_BASE", "ou=groups,dc=test")
    monkeypatch.setenv("LDAP_USE_SSL", "false")
    from shared.config.settings import get_settings
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _make_entry(dn: str, email: str, display: str, groups: list[str]):
    entry = MagicMock()
    entry.entry_dn = dn
    entry.mail = email
    entry.displayName = display
    entry.memberOf = groups
    return entry


@pytest.mark.asyncio
async def test_ldap_authenticate_success(ldap_settings):
    mock_entry = _make_entry(
        "cn=alice,ou=users,dc=test", "alice@test.com", "Alice",
        ["cn=admins,ou=groups,dc=test"],
    )

    svc_conn = MagicMock()
    svc_conn.bound = True
    svc_conn.result = {"result": 0}
    svc_conn.entries = [mock_entry]

    user_conn = MagicMock()
    user_conn.bind.return_value = True

    with patch("src.auth.ldap_backend._Server") as MockServer, \
         patch("src.auth.ldap_backend._Connection") as MockConn, \
         patch("src.auth.ldap_backend._escape", side_effect=lambda x: x):
        MockConn.side_effect = [svc_conn, user_conn]

        from src.auth.ldap_backend import LdapAuthBackend
        backend = LdapAuthBackend()
        identity = await backend.authenticate(
            tenant_id="t1", email="alice@test.com", password="secret"
        )

    assert identity is not None
    assert identity.email == "alice@test.com"
    assert identity.display_name == "Alice"
    assert identity.source_backend == "ldap"
    assert "ldap_dn" in identity.raw_claims


@pytest.mark.asyncio
@pytest.mark.parametrize("directory, id_attribute", [
    ("OFFLINE_AD_2012_R2", "objectGUID"), ("OFFLINE_SLAPD_2_4", "entryUUID"),
])
async def test_each_directory_kind_signs_in_with_its_own_identifier(
    ldap_settings, monkeypatch, directory, id_attribute,
):
    """No directory schema has both identifiers the backend asks for, so the
    schema must not decide whether the search is sent."""
    import ldap3

    from src.auth import ldap_backend

    def server(url, *, get_info=ldap3.SCHEMA, **_options):
        made = ldap3.Server("directory", get_info=ldap3.NONE if get_info == ldap3.NONE else getattr(ldap3, directory))
        seed = ldap3.Connection(made, client_strategy=ldap3.MOCK_SYNC).strategy
        seed.add_entry("cn=svc,dc=test", {"cn": "svc", "userPassword": "svc-pw"})
        seed.add_entry("cn=alice,ou=users,dc=test", {
            "cn": "alice", "mail": "alice@test.com", "displayName": "Alice", "userPassword": "secret",
            "memberOf": ["cn=admins,ou=groups,dc=test", "cn=bi,ou=groups,dc=test"], id_attribute: b"0123456789abcdef",
        })
        return made

    def connection(*args, auto_bind, **options):
        made = ldap3.Connection(*args, client_strategy=ldap3.MOCK_SYNC, **options)
        if auto_bind:  # the mock strategy leaves this to the caller
            made.bind()
        return made

    monkeypatch.setattr(ldap_backend, "_Server", server)
    monkeypatch.setattr(ldap_backend, "_Connection", connection)
    backend = ldap_backend.LdapAuthBackend()
    signed_in = await backend.authenticate(tenant_id="t1", email="alice@test.com", password="secret")
    # The mock strategy does not decode text values, so only the identifier is compared.
    assert signed_in is not None and len(signed_in.groups) == 2
    assert signed_in.directory_id == f"{id_attribute}:{b'0123456789abcdef'.hex()}"
    assert await backend.authenticate(tenant_id="t1", email="alice@test.com", password="wrong") is None


@pytest.mark.asyncio
async def test_ldap_authenticate_bad_password(ldap_settings):
    mock_entry = _make_entry("cn=alice,ou=users,dc=test", "alice@test.com", "Alice", [])

    svc_conn = MagicMock()
    svc_conn.bound = True
    svc_conn.result = {"result": 0}
    svc_conn.entries = [mock_entry]

    user_conn = MagicMock()
    user_conn.bind.return_value = False
    user_conn.result = {"result": 49}

    with patch("src.auth.ldap_backend._Server"), \
         patch("src.auth.ldap_backend._Connection") as MockConn, \
         patch("src.auth.ldap_backend._escape", side_effect=lambda x: x):
        MockConn.side_effect = [svc_conn, user_conn]

        from src.auth.ldap_backend import LdapAuthBackend
        backend = LdapAuthBackend()
        identity = await backend.authenticate(
            tenant_id="t1", email="alice@test.com", password="wrong"
        )

    assert identity is None


@pytest.mark.asyncio
async def test_ldap_authenticate_user_not_found(ldap_settings):
    svc_conn = MagicMock()
    svc_conn.bound = True
    svc_conn.result = {"result": 0}
    svc_conn.entries = []

    with patch("src.auth.ldap_backend._Server"), \
         patch("src.auth.ldap_backend._Connection") as MockConn, \
         patch("src.auth.ldap_backend._escape", side_effect=lambda x: x):
        MockConn.return_value = svc_conn

        from src.auth.ldap_backend import LdapAuthBackend
        backend = LdapAuthBackend()
        identity = await backend.authenticate(
            tenant_id="t1", email="nobody@test.com", password="pw"
        )

    assert identity is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "reason"), [
    ("service_bind", "service account cannot bind"),
    ("search", "user search failed"),
    ("user_bind", "LDAP result 52"),
    ("certificate", "certificate verify failed: Missing Authority Key Identifier"),
])
async def test_ldap_directory_failure_is_an_outage_not_a_wrong_password(ldap_settings, caplog, failure, reason):
    """Only the directory's invalidCredentials answer rejects a password. A
    refused certificate, a failed service bind (an expired service password),
    a failed search or any other bind refusal raises, so sign-in reports an
    outage and lockout does not count it (Bug-13794)."""
    from ldap3.core.exceptions import LDAPSocketOpenError
    from src.auth.ldap_backend import DirectoryUnavailable, LdapAuthBackend

    svc_conn = MagicMock()
    svc_conn.bound = failure != "service_bind"
    svc_conn.entries = [_make_entry("cn=alice,ou=users,dc=test", "alice@test.com", "Alice", [])]
    svc_conn.result = {"result": 51 if failure == "search" else 0, "description": "busy"}
    user_conn = MagicMock()
    user_conn.bind.return_value = False
    user_conn.result = {"result": 52, "description": "unavailable"}

    connections = [svc_conn, user_conn]
    if failure == "certificate":
        connections = LDAPSocketOpenError(f"socket ssl wrapping error: {reason}")

    with patch("src.auth.ldap_backend._Server"), \
         patch("src.auth.ldap_backend._Connection") as MockConn, \
         patch("src.auth.ldap_backend._escape", side_effect=lambda x: x):
        MockConn.side_effect = connections
        with pytest.raises(DirectoryUnavailable):
            await LdapAuthBackend().authenticate(
                tenant_id="t1", email="alice@test.com", password="pw"
            )

        from shared.auth.backend import AuthChain
        MockConn.side_effect = connections
        outcome = await AuthChain([LdapAuthBackend()]).authenticate_outcome(
            tenant_id="t1", email="alice@test.com", password="pw"
        )

    assert outcome.backend_error
    assert isinstance(outcome.error, DirectoryUnavailable)
    # One log line names the reason, whatever the traceback holds (Bug-19520).
    message = next(r.getMessage() for r in caplog.records if "could not check the credentials" in r.getMessage())
    assert reason in message


@pytest.mark.parametrize("ca_file", [False, True])
def test_every_directory_connection_verifies_the_server_certificate(ldap_settings, monkeypatch, tmp_path, ca_file):
    """LDAPS checks the directory's certificate and host name, against the
    system trust store or the configured authority (Bug-13799)."""
    import ssl

    from shared.config.settings import get_settings
    from src.auth import ldap_backend

    if ca_file:
        ca = tmp_path / "directory-ca.pem"
        ca.write_text("unused by the patched server")
        monkeypatch.setenv("LDAP_CA_CERT_FILE", str(ca))
        get_settings.cache_clear()
    servers = []
    conn = MagicMock(bound=True, entries=[], result={"result": 0})
    monkeypatch.setattr(ldap_backend, "_Server", lambda *a, **k: servers.append(k) or object())
    monkeypatch.setattr(ldap_backend, "_Connection", lambda *a, **k: conn)
    backend = ldap_backend.LdapAuthBackend()

    assert backend._sync_authenticate("alice@test.com", "pw") is None
    assert backend._sync_lookup_principal("alice@TEST", "TEST") is None
    with pytest.raises(ldap_backend.DirectoryAccountDisabled):
        backend._sync_lookup_linked_user("alice@test.com", "entryUUID:00")
    assert len(servers) == 3
    for options in servers:
        assert options["tls"].validate == ssl.CERT_REQUIRED
        assert options["tls"].ca_certs_file == (str(tmp_path / "directory-ca.pem") if ca_file else None)


@pytest.mark.asyncio
async def test_ldap_reports_unavailable_when_unconfigured(ldap_settings, monkeypatch):
    from shared.auth.backend import AuthChain
    from src.auth.ldap_backend import LdapAuthBackend

    backend = LdapAuthBackend()
    monkeypatch.setattr(backend, "_url", "")
    outcome = await AuthChain([backend]).authenticate_outcome(
        tenant_id="t1", email="a@b.com", password="pw"
    )
    assert outcome.backend_error
