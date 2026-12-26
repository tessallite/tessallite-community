"""LDAP auth backend — bind-and-search authentication.

Flow:
1. Bind to LDAP with service credentials (LDAP_BIND_DN / LDAP_BIND_PASSWORD).
2. Search for the user by email using the configured filter.
3. Attempt a user-credential bind with the discovered DN + supplied password.
4. If the bind succeeds, extract email, display name, and group memberships.
5. Return a ``UserIdentity`` for the auth chain.

Bug-5274: all synchronous ldap3 network calls are dispatched via
``asyncio.to_thread`` so they do not block the event loop.

Every connection verifies the directory server's certificate and host name
(``LDAP_CA_CERT_FILE`` names an internal certificate authority). A directory
that cannot answer raises ``DirectoryUnavailable`` (or the ldap3 error), so a
sign-in reports an outage instead of a wrong password; only the directory's
``invalidCredentials`` answer rejects the password. The directory is the same
for every tenant (``deployment_wide``), so a cross-tenant sign-in binds once.
"""
from __future__ import annotations

import asyncio
import logging
import re
import ssl
from typing import Any

from shared.auth.backend import UserIdentity
from shared.config.settings import get_settings

from src.auth.directory_account import DirectoryAccountDisabled, DirectoryBindingRequired

logger = logging.getLogger(__name__)
# Active Directory's account flags: ACCOUNTDISABLE and NORMAL_ACCOUNT.
_ACCOUNT_CONTROL = "userAccountControl"
_ACCOUNT_DISABLED = 0x0002
_NORMAL_ACCOUNT = 0x0200
_DIRECTORY_ID_ATTRIBUTES = ("entryUUID", "objectGUID")
_INVALID_CREDENTIALS = 49

try:
    import ldap3 as _ldap3
    from ldap3 import Server as _Server, Connection as _Connection
except ImportError:
    _ldap3 = None  # type: ignore[assignment]
    _Server = None  # type: ignore[assignment,misc]
    _Connection = None  # type: ignore[assignment,misc]


def _escape(value: str) -> str:
    if _ldap3 is not None:
        return _ldap3.utils.conv.escape_filter_chars(value)
    return value


def principal_names(principal: str, home_realm: str | None) -> tuple[str | None, str | None]:
    """``(upn, account)`` to search the directory for a Windows principal.

    ``user@REALM`` searches the UPN, and the account name too only when REALM
    is *home_realm*. ``DOMAIN\\user`` searches the account name only when
    DOMAIN is *home_realm*'s first label (its down-level name). Anything else
    names no account of this directory: a same-named user of another realm or
    of an outside e-mail domain is not this directory's user (review C-1).
    """
    principal = (principal or "").strip()
    home = (home_realm or "").strip().casefold()
    if "\\" in principal:
        domain, account = principal.rsplit("\\", 1)
        if home and account and domain.casefold() == home.split(".")[0]:
            return None, account
        return None, None
    if "@" in principal:
        account, realm = principal.split("@", 1)
        if not account or not realm:
            return None, None
        return principal, (account if home and realm.casefold() == home else None)
    return None, None


def _directory_id_filter(directory_id: str) -> str | None:
    """A search filter for the entry whose ID ``_identity`` recorded, every
    octet escaped as RFC 4515 allows for any attribute value."""
    name, _, value = directory_id.partition(":")
    if name not in _DIRECTORY_ID_ATTRIBUTES or not value:
        return None
    try:
        raw = bytes.fromhex(value)
    except ValueError:
        return None
    return f"({name}=" + "".join(f"\\{octet:02x}" for octet in raw) + ")"


class _PrincipalSearchRefused(Exception):
    """A failed or ambiguous search is terminal, unlike a successful no-match."""


class DirectoryUnavailable(Exception):
    """The directory could not check the password: not a wrong password."""


class LdapAuthBackend:
    name: str = "ldap"
    deployment_wide = True
    _ca_file: str = ""

    def __init__(self) -> None:
        s = get_settings()
        self._url = s.LDAP_URL
        self._bind_dn = s.LDAP_BIND_DN
        self._bind_pw = s.LDAP_BIND_PASSWORD
        self._user_base = s.LDAP_USER_SEARCH_BASE
        self._user_filter = s.LDAP_USER_SEARCH_FILTER
        self._group_base = s.LDAP_GROUP_SEARCH_BASE
        self._group_attr = s.LDAP_GROUP_ATTRIBUTE
        self._email_attr = s.LDAP_EMAIL_ATTRIBUTE
        self._display_attr = s.LDAP_DISPLAY_NAME_ATTRIBUTE
        self._use_ssl = s.LDAP_USE_SSL
        self._principal_filter = s.LDAP_PRINCIPAL_SEARCH_FILTER
        self._ca_file = s.LDAP_CA_CERT_FILE

    def _server(self, **options):
        """A directory server whose certificate and host name are verified.

        The directory's schema is not read: with one, ldap3 refuses a search
        that names an attribute the schema lacks, and no directory has every
        attribute in ``_DIRECTORY_ID_ATTRIBUTES``.
        """
        tls = _ldap3.Tls(validate=ssl.CERT_REQUIRED, ca_certs_file=self._ca_file or None)
        return _Server(
            self._url, use_ssl=self._use_ssl, tls=tls, get_info=_ldap3.NONE, **options,
        )

    def _sync_authenticate(self, email: str, password: str) -> UserIdentity | None:
        """Run the blocking ldap3 bind-and-search sequence synchronously.

        Bug-5274: extracted so ``authenticate`` can dispatch this via
        ``asyncio.to_thread``, keeping the event loop unblocked.
        """
        try:
            server = self._server()
            svc_conn = self._service_connection(server)
            if not svc_conn.bound:
                svc_conn.unbind()
                raise DirectoryUnavailable("the service account cannot bind")
            search_filter = self._user_filter.replace("{email}", _escape(email))
            entry = self._search_one(svc_conn, search_filter)

            # Explicit bind keeps a normal refusal distinct from a connection
            # failure. A miss probes the same second connection anonymously so
            # its availability cannot reveal whether the search found a DN.
            if not password:
                return None
            user_dn = str(entry.entry_dn).strip() if entry is not None and entry.entry_dn else None
            credentials = (user_dn, password) if user_dn else (None, None)
            user_conn = _Connection(server, *credentials, auto_bind=False, raise_exceptions=False)
            try:
                if not user_conn.bind():
                    result = (user_conn.result or {}).get("result")
                    if result != _INVALID_CREDENTIALS:
                        raise DirectoryUnavailable(f"the user bind ended with LDAP result {result}")
                    return None
                if not user_dn:
                    return None
                return self._identity(entry, fallback_email=email)
            finally:
                user_conn.unbind()
        except (OSError, _ldap3.core.exceptions.LDAPException) as exc:
            raise DirectoryUnavailable(str(exc)) from exc

    def _service_connection(self, server, **options):
        return _Connection(
            server, self._bind_dn, self._bind_pw,
            auto_bind=True, raise_exceptions=False, read_only=True,
            check_names=False, **options,
        )

    def _search_one(
        self, svc_conn, search_filter: str, *, unique: bool = False, unbind: bool = True,
        profile: tuple[str, ...] = (),
    ):
        """Return one entry or a successful no-match; principal refusals raise.

        Principal lookup may retain the service connection for its bounded
        fallback. Password lookup keeps its original unbind lifecycle, and
        a failed search is an outage, not an unknown user.
        """
        try:
            svc_conn.search(
                self._user_base, search_filter,
                search_scope="SUBTREE",
                attributes=[
                    self._email_attr, self._display_attr, self._group_attr, _ACCOUNT_CONTROL,
                    *_DIRECTORY_ID_ATTRIBUTES, *profile,
                ],
            )
            if not svc_conn.result or svc_conn.result.get("result") != 0:
                if unique:
                    raise _PrincipalSearchRefused("LDAP principal search failed")
                raise DirectoryUnavailable("the user search failed")
            entries = list(svc_conn.entries)
            if unique and len(entries) > 1:
                raise _PrincipalSearchRefused("LDAP principal search was ambiguous")
            return entries[0] if entries else None
        finally:
            if unbind:
                svc_conn.unbind()

    @staticmethod
    def _value(entry, attr: str) -> str:
        """An attribute's value as text, ``""`` when absent or empty. ``str()``
        of an empty ldap3 attribute is ``"[]"`` (review C-2)."""
        raw = getattr(entry, attr, None)
        value = getattr(raw, "value", raw)  # an ldap3 Attribute, or a plain value
        if isinstance(value, (list, tuple)):
            value = value[0] if value else ""
        return "" if value is None else str(value).strip()

    def _identity(self, entry, *, fallback_email: str) -> UserIdentity:
        user_dn = str(entry.entry_dn)
        user_email = self._value(entry, self._email_attr) or fallback_email
        display_name = self._value(entry, self._display_attr)
        # F-021-04: the directory search authoritatively returns the group
        # attribute on the entry. When the attribute is present (even empty) the
        # membership is authoritative — an LDAP user removed from every group is
        # a real de-provisioning signal. When the attribute is entirely absent
        # from the entry, treat it as indeterminate (fail closed, no revoke).
        groups_claim_present = hasattr(entry, self._group_attr)
        groups_raw = getattr(entry, self._group_attr, [])
        groups = [str(g) for g in groups_raw] if groups_raw else []
        directory_id = None
        for name in _DIRECTORY_ID_ATTRIBUTES:
            values = getattr(getattr(entry, name, None), "raw_values", None) or ()
            if len(values) == 1 and isinstance(values[0], bytes) and values[0]:
                directory_id = f"{name}:{values[0].hex()}"
                break

        return UserIdentity(
            email=user_email,
            display_name=display_name,
            groups=groups,
            source_backend=self.name,
            raw_claims={"ldap_dn": user_dn},
            groups_claim_present=groups_claim_present,
            directory_id=directory_id,
        )

    def _sync_lookup_principal(self, principal: str, home_realm: str | None) -> UserIdentity | None:
        upn, account = principal_names(principal, home_realm)
        if upn is None and account is None:
            return None
        svc_conn = self._service_connection(self._server())
        if not svc_conn.bound:
            logger.warning("LDAP service bind failed: %s", svc_conn.result)
            return None
        # A part that must not match (the account name of another realm, a
        # missing UPN) is replaced by a value no entry holds: the escaped NUL
        # byte (``\00`` in an LDAP filter) is not a valid name character.
        never = _escape(principal) + "\\00"
        try:
            for upn_value, sam_value in ((upn, None), (None, account)):
                if upn_value is None and sam_value is None:
                    continue
                search_filter = (
                    self._principal_filter
                    .replace("{upn}", _escape(upn_value) if upn_value else never)
                    .replace("{sam}", _escape(sam_value) if sam_value else never)
                )
                entry = self._search_one(svc_conn, search_filter, unique=True, unbind=False)
                if entry is not None:
                    identity = self._identity(entry, fallback_email="")
                    return identity if identity.email.strip() else None
        except (_PrincipalSearchRefused, _ldap3.core.exceptions.LDAPException) as exc:
            logger.warning("LDAP principal lookup refused: %s: %s", type(exc).__name__, exc)
        finally:
            svc_conn.unbind()
        return None

    async def lookup_principal(self, principal: str, *, home_realm: str | None = None) -> UserIdentity | None:
        """Directory identity for an already-authenticated Windows principal.

        Used by XMLA Windows sign-in: Kerberos has proved who the caller is,
        so there is no user bind; the entry found by ``userPrincipalName`` or
        ``sAMAccountName`` supplies the e-mail and groups exactly as an LDAP
        password sign-in would. ``None`` when LDAP is not configured, the
        principal has no single entry, or the entry has no e-mail. The account
        name alone is matched only when the principal's realm (or down-level
        domain) is *home_realm*, the directory's own; otherwise only the full
        UPN is (review C-1).
        """
        from src.auth.chain import ldap_backend_enabled

        if not ldap_backend_enabled() or not self._url or _Server is None or _Connection is None:
            return None
        return await asyncio.to_thread(self._sync_lookup_principal, principal, home_realm)

    def _lookup_connection(self):
        server = self._server(connect_timeout=2)
        return self._service_connection(server, auto_referrals=False, receive_timeout=2)

    def _check_account(self, entry) -> None:
        control = self._value(entry, _ACCOUNT_CONTROL)
        if control.isdigit() and int(control) & _ACCOUNT_DISABLED:
            raise DirectoryAccountDisabled

    @staticmethod
    def _account_enabled(entry) -> bool:
        """The directory states that the account is enabled. A readable entry is
        not that evidence: require a single AD normal-user flag set with
        ACCOUNTDISABLE clear. Other directories require another password bind."""
        values = getattr(getattr(entry, _ACCOUNT_CONTROL, None), "raw_values", None)
        if not values or len(values) != 1:
            return False
        raw = values[0]
        if not isinstance(raw, bytes) or not raw.isdigit() or len(raw) > 10:
            return False
        flags = int(raw)
        return flags <= 0xFFFFFFFF and bool(flags & _NORMAL_ACCOUNT) and not flags & _ACCOUNT_DISABLED

    def _sync_lookup_linked_user(
        self, email: str, directory_id: str, profile: tuple[str, ...] = (), require_enabled: bool = False,
    ) -> UserIdentity | None:
        conn = self._lookup_connection()
        try:
            if not conn.bound:
                return None
            id_filter = _directory_id_filter(directory_id)
            if not id_filter:
                raise DirectoryBindingRequired
            entry = self._search_one(
                conn, self._user_filter.replace("{email}", _escape(email)), unique=True, unbind=False, profile=profile,
            )
            identity = None if entry is None else self._identity(entry, fallback_email="")
            if identity is None or identity.directory_id != directory_id:
                # The tenant filter can exclude a disabled entry. Only the
                # stable ID can establish its status, never restore its grants.
                linked = self._search_one(conn, id_filter, unique=True, unbind=False)
                if linked is None:
                    raise DirectoryAccountDisabled
                self._check_account(linked)
                return None
            self._check_account(entry)
            if identity.email.casefold() != email.casefold():
                return None
            if require_enabled and not self._account_enabled(entry):
                return None
            for name in profile:
                attribute = getattr(entry, name, None)
                values = getattr(attribute, "values", attribute)
                if isinstance(values, str):
                    values = [values]
                if isinstance(values, list) and values and all(isinstance(v, str) and v for v in values):
                    identity.raw_claims[name] = values
            return identity if profile or identity.groups_claim_present else None
        finally:
            conn.unbind()

    async def lookup_linked_user(
        self, email: str, directory_id: str, *, claims: tuple[str, ...] = (), require_enabled: bool = False,
    ) -> UserIdentity | None:
        """Read groups for the same LDAP entry verified at sign-in.
        ``require_enabled`` also requires the directory to state that the
        account is enabled.

        Raises ``DirectoryAccountDisabled`` when the entry is disabled in
        Active Directory or no longer in the user search base."""
        from src.auth.chain import ldap_backend_enabled

        if not ldap_backend_enabled() or not self._url or _ldap3 is None or not directory_id:
            return None
        try:
            profile = tuple(
                name for name in claims
                if re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", name)
                and name.casefold() != self._group_attr.casefold()
            )
            return await asyncio.to_thread(
                self._sync_lookup_linked_user, email, directory_id, profile, require_enabled,
            )
        except (_PrincipalSearchRefused, _ldap3.core.exceptions.LDAPException, OSError) as exc:
            logger.warning("LDAP group verification unavailable (%s: %s)", type(exc).__name__, exc)
            return None

    def _sync_lookup_entry(self, email: str) -> UserIdentity | None:
        conn = self._lookup_connection()
        try:
            if not conn.bound:
                return None
            entry = self._search_one(
                conn, self._user_filter.replace("{email}", _escape(email)), unique=True, unbind=False,
            )
        finally:
            conn.unbind()
        identity = None if entry is None else self._identity(entry, fallback_email="")
        if identity is None or identity.email.casefold() != email.casefold() or not identity.directory_id:
            return None
        self._check_account(entry)
        return identity

    async def lookup_entry(self, email: str) -> UserIdentity | None:
        """The single directory entry holding *email*, or ``None`` when LDAP is
        not configured, unavailable, or has no single entry for it."""
        from src.auth.chain import ldap_backend_enabled

        if not ldap_backend_enabled() or not self._url or _ldap3 is None or not email:
            return None
        try:
            return await asyncio.to_thread(self._sync_lookup_entry, email)
        except (_PrincipalSearchRefused, _ldap3.core.exceptions.LDAPException, OSError) as exc:
            logger.warning("LDAP entry lookup unavailable (%s: %s)", type(exc).__name__, exc)
            return None

    async def authenticate(
        self, *, tenant_id: str, email: str, password: str, **kwargs: Any
    ) -> UserIdentity | None:
        if not self._url or _Server is None or _Connection is None:
            raise DirectoryUnavailable("LDAP_URL is empty or ldap3 is not installed")
        return await asyncio.to_thread(self._sync_authenticate, email, password)
