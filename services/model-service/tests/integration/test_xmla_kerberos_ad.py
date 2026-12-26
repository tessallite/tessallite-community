"""XMLA Windows sign-in against a real Active Directory (Bug-10554).

Runs only with ``KERBEROS_AD_TEST=1`` beside a Samba AD domain controller
(see ``docs/guides/guides_ldap-ad-sso-test-rig.md``, section "Kerberos for
XMLA Windows sign-in"). A real client ticket for the gateway's HTTP service
principal is accepted with the exported keytab, and the principal is mapped
to its directory e-mail, exactly as the sign-in endpoint does.

Environment: ``KRB5_KTNAME`` (keytab), ``KERBEROS_AD_SERVICE``
(``HTTP@host``), ``KERBEROS_AD_USER`` / ``KERBEROS_AD_PASSWORD`` (a domain
user with a ``mail``), ``KERBEROS_AD_EMAIL`` (that mail), and the LDAP_*
settings of the directory.
"""
from __future__ import annotations

import os
import subprocess

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("KERBEROS_AD_TEST") != "1",
        reason="needs the Samba AD rig (KERBEROS_AD_TEST=1)",
    ),
]


@pytest.fixture(scope="module")
def client_ticket():
    gssapi = pytest.importorskip("gssapi")
    user = os.environ["KERBEROS_AD_USER"]
    subprocess.run(
        ["kinit", user], input=os.environ["KERBEROS_AD_PASSWORD"].encode(),
        check=True, capture_output=True,
    )
    yield gssapi
    subprocess.run(["kdestroy"], check=False, capture_output=True)


def _initiate(gssapi):
    service = gssapi.Name(
        os.environ["KERBEROS_AD_SERVICE"], name_type=gssapi.NameType.hostbased_service,
    )
    spnego = gssapi.Mechanism.from_sasl_name("SPNEGO")
    ctx = gssapi.SecurityContext(name=service, usage="initiate", mech=spnego)
    return ctx, ctx.step()


@pytest.fixture(autouse=True)
def _fresh_settings():
    from shared.config.settings import get_settings
    from src.auth.chain import ldap_backend_enabled

    get_settings.cache_clear()
    # A disabled directory answers None to every lookup, like a refusal.
    assert ldap_backend_enabled(), "set AUTH_BACKENDS=local,ldap and LDAP_ENABLED=true"
    yield
    get_settings.cache_clear()


async def test_ticket_accepted_and_mapped_to_the_directory_email(client_ticket):
    from src.auth.kerberos import accept_kerberos
    from src.auth.ldap_backend import LdapAuthBackend

    client_ctx, token = _initiate(client_ticket)
    assert token[:1] == b"\x60"  # an SPNEGO initial token, not NTLM

    result = await accept_kerberos(token)
    realm_user = os.environ["KERBEROS_AD_USER"]
    assert result.principal.lower() == realm_user.lower()
    # Mutual authentication: the client accepts the server's answer.
    client_ctx.step(result.response_token)
    assert client_ctx.complete

    assert result.service_realm == "TESSALLITE.LOCAL"
    identity = await LdapAuthBackend().lookup_principal(result.principal, home_realm=result.service_realm)
    assert identity is not None
    assert identity.email == os.environ["KERBEROS_AD_EMAIL"]
    assert identity.source_backend == "ldap"


async def test_replayed_ticket_is_refused(client_ticket):
    from src.auth.kerberos import KerberosRejected, accept_kerberos

    _ctx, token = _initiate(client_ticket)
    await accept_kerberos(token)
    with pytest.raises(KerberosRejected):
        await accept_kerberos(token)


async def test_unknown_principal_has_no_identity():
    from src.auth.ldap_backend import LdapAuthBackend

    assert await LdapAuthBackend().lookup_principal("nobody@TESSALLITE.LOCAL") is None


async def test_down_level_name_of_the_home_domain_resolves():
    from src.auth.ldap_backend import LdapAuthBackend

    user = os.environ["KERBEROS_AD_USER"].split("@", 1)[0]
    identity = await LdapAuthBackend().lookup_principal(f"TESSALLITE\\{user}", home_realm="TESSALLITE.LOCAL")
    assert identity is not None
    assert identity.email == os.environ["KERBEROS_AD_EMAIL"]


async def test_a_same_named_user_of_another_realm_or_mail_domain_is_refused():
    """Review C-1: the realm or domain decides, not the account name alone."""
    from src.auth.ldap_backend import LdapAuthBackend

    user = os.environ["KERBEROS_AD_USER"].split("@", 1)[0]
    directory = LdapAuthBackend()
    for foreign in (f"{user}@PARTNER.EXAMPLE", f"PARTNER\\{user}", f"{user}@gmail.com"):
        assert await directory.lookup_principal(foreign, home_realm="TESSALLITE.LOCAL") is None, foreign


async def test_an_account_without_mail_has_no_identity():
    """Review C-2: the mail-less Administrator mapped to the e-mail "[]"."""
    from src.auth.ldap_backend import LdapAuthBackend

    assert await LdapAuthBackend().lookup_principal(
        "Administrator@TESSALLITE.LOCAL", home_realm="TESSALLITE.LOCAL",
    ) is None
