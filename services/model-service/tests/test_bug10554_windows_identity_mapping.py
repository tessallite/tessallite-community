"""XMLA Windows sign-in maps a principal to exactly one directory user (review C-1..C-3).

Found by the group 28 deep review against a Samba AD domain controller: the
realm or domain of a principal was discarded, so ``ana@PARTNER.EXAMPLE``,
``PARTNER\\ana`` and ``ana@gmail.com`` all signed in as this directory's
``ana``; an entry with no mail gave the e-mail ``"[]"``; and the first of
several matches was taken with no password bind to prove it.

Guard: this module (and ``tests/integration/test_xmla_kerberos_ad.py`` on the
Samba rig). Tier: T3.
"""
from __future__ import annotations

import types

import pytest

from src.auth import ldap_backend
from src.auth.ldap_backend import LdapAuthBackend, principal_names

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(("principal", "home", "expected"), [
    ("ana@TESSALLITE.LOCAL", "TESSALLITE.LOCAL", ("ana@TESSALLITE.LOCAL", "ana")),
    ("ana@tessallite.local", "TESSALLITE.LOCAL", ("ana@tessallite.local", "ana")),
    ("TESSALLITE\\ana", "TESSALLITE.LOCAL", (None, "ana")),
    # Another realm, another domain, an outside e-mail: never the account name.
    ("ana@PARTNER.EXAMPLE", "TESSALLITE.LOCAL", ("ana@PARTNER.EXAMPLE", None)),
    ("PARTNER\\ana", "TESSALLITE.LOCAL", (None, None)),
    ("ana@gmail.com", "TESSALLITE.LOCAL", ("ana@gmail.com", None)),
    # EffectiveUserName (no home realm): the full UPN only.
    ("bob@corp.example", None, ("bob@corp.example", None)),
    ("CORP\\bob", None, (None, None)),
    ("bob", "TESSALLITE.LOCAL", (None, None)),
])
def test_only_the_directorys_own_realm_matches_by_account_name(principal, home, expected):
    assert principal_names(principal, home) == expected


class _Attr:
    """An ldap3 attribute: ``str()`` of an empty one is "[]"."""

    def __init__(self, value):
        self.value = value

    def __str__(self):
        return "[]" if self.value in (None, []) else str(self.value)


class _Entry:
    def __init__(self, dn, **attrs):
        self.entry_dn = dn
        for name, value in attrs.items():
            setattr(self, name, _Attr(value))


class _Conn:
    def __init__(self, entries):
        self.entries = entries
        self.bound = True
        self.filters = []
        self.result = {"result": 0}

    def search(self, _base, search_filter, **_kw):
        assert self.bound
        self.filters.append(search_filter)

    def unbind(self):
        self.bound = False


def _backend(monkeypatch, entries):
    conn = _Conn(entries)
    monkeypatch.setattr(ldap_backend, "_Server", lambda *a, **k: object())
    monkeypatch.setattr(ldap_backend, "_Connection", lambda *a, **k: conn)
    backend = LdapAuthBackend.__new__(LdapAuthBackend)
    backend._url, backend._use_ssl, backend._bind_dn, backend._bind_pw = "ldap://dc", False, "cn=svc", "pw"
    backend._user_base = "dc=tessallite,dc=local"
    backend._email_attr, backend._display_attr, backend._group_attr = "mail", "displayName", "memberOf"
    backend._principal_filter = "(|(userPrincipalName={upn})(sAMAccountName={sam}))"
    return backend, conn


def test_an_entry_without_mail_is_refused(monkeypatch):
    """C-2: an empty mail attribute read as the e-mail "[]"."""
    backend, _ = _backend(monkeypatch, [_Entry("cn=Administrator", mail=None, displayName="Admin")])
    assert backend._sync_lookup_principal("Administrator@TESSALLITE.LOCAL", "TESSALLITE.LOCAL") is None


def test_several_matching_entries_are_refused(monkeypatch):
    """C-3: without a password bind the first match proves nothing."""
    entries = [_Entry("cn=a", mail="a@example.com"), _Entry("cn=b", mail="b@example.com")]
    backend, _ = _backend(monkeypatch, entries)
    assert backend._sync_lookup_principal("ana@TESSALLITE.LOCAL", "TESSALLITE.LOCAL") is None


def test_a_foreign_realm_searches_the_upn_only(monkeypatch):
    """C-1: the account-name part of the filter can match no entry."""
    backend, conn = _backend(monkeypatch, [_Entry("cn=ana", mail="ana@example.com")])
    identity = backend._sync_lookup_principal("ana@PARTNER.EXAMPLE", "TESSALLITE.LOCAL")
    assert identity is not None and identity.email == "ana@example.com"  # the fake matches any filter
    assert "(sAMAccountName=ana)" not in conn.filters[0]
    assert "(userPrincipalName=ana@PARTNER.EXAMPLE)" in conn.filters[0]


def test_the_home_realm_matches_by_upn_or_account_name(monkeypatch):
    backend, conn = _backend(monkeypatch, [_Entry("cn=ana", mail="ana@example.com", displayName="Ana")])
    identity = backend._sync_lookup_principal("ana@TESSALLITE.LOCAL", "TESSALLITE.LOCAL")
    assert (identity.email, identity.display_name) == ("ana@example.com", "Ana")
    assert "(userPrincipalName=ana@TESSALLITE.LOCAL)" in conn.filters[0]
    assert "(sAMAccountName=ana)" not in conn.filters[0]


@pytest.mark.parametrize("upn_state,expected,hops", [
    ("match", "rightful@example.com", 1),
    ("absent", "sam@example.com", 2),
    ("ambiguous", None, 1),
    ("failed", None, 1),
])
def test_upn_precedence_never_selects_a_cross_colliding_sam(monkeypatch, upn_state, expected, hops):
    """Bug-12531: no-match alone permits same-realm account-name fallback."""
    rightful = _Entry("cn=rightful", mail="rightful@example.com")
    sam = _Entry("cn=sam", mail="sam@example.com")
    backend, conn = _backend(monkeypatch, [])

    def search(_base, search_filter, **_kwargs):
        assert conn.bound, "both bounded searches must own a live service connection"
        conn.filters.append(search_filter)
        upn = "(userPrincipalName=ana@TESSALLITE.LOCAL)" in search_filter
        account = "(sAMAccountName=ana)" in search_filter
        conn.result = {"result": 51 if upn and upn_state == "failed" else 0}
        matches = ([] if upn_state in {"absent", "failed"} else
                   [rightful, sam] if upn_state == "ambiguous" else [rightful]) if upn else []
        conn.entries = matches + ([sam] if account else [])

    conn.search = search
    identity = backend._sync_lookup_principal("ana@TESSALLITE.LOCAL", "TESSALLITE.LOCAL")
    assert (identity.email if identity else None) == expected
    assert len(conn.filters) == hops and not conn.bound


@pytest.mark.asyncio
@pytest.mark.parametrize("backends,enabled", [("local,ldap", False), ("local", True)])
async def test_disabled_ldap_policy_prevents_principal_directory_io(monkeypatch, backends, enabled):
    """Bug-12498: verified Windows names still obey the configured auth chain."""
    from src.auth import chain

    backend, conn = _backend(monkeypatch, [_Entry("cn=ana", mail="ana@example.com")])
    monkeypatch.setattr(chain, "get_settings", lambda: types.SimpleNamespace(
        AUTH_BACKENDS=backends, LDAP_ENABLED=enabled,
    ))
    assert await backend.lookup_principal("ana@TESSALLITE.LOCAL", home_realm="TESSALLITE.LOCAL") is None
    assert conn.filters == []
