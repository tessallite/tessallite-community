"""Live LDAP verification for SAML and OIDC accounts held in the tenant's LDAP directory.

Identity providers such as Keycloak or AD FS often sign users in from the same
directory that Tessallite's LDAP settings read. A SAML or OIDC account that has
no Entra or Okta link is bound, at each interactive sign-in, to the single LDAP
entry that holds its e-mail, by that entry's stable ID. Token sessions then
re-read that entry: a group the provider released at sign-in stays in force
only while the entry is still a member, and a disabled or removed entry ends
token access.

The provider names a group by its common name or its full distinguished name,
so a released group matches a current ``memberOf`` value by either. A token
session never holds a group the provider did not release at the last
interactive sign-in.
"""
from __future__ import annotations

import hashlib
import json

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth.backend import UserIdentity
from shared.db.models import LocalUser
from src.auth.directory_account import DirectoryAccountDisabled
from src.auth.ldap_backend import LdapAuthBackend
from src.auth.sso_overlay import read_sso_overlay

try:
    from ldap3.core.exceptions import LDAPInvalidDnError as _InvalidDn
    from ldap3.utils.dn import parse_dn as _parse_dn
except ImportError:  # pragma: no cover - ldap3 is a model-service dependency
    _parse_dn = None
    _InvalidDn = ValueError


def _provider(overlay: dict, backend: str) -> tuple[str, str] | None:
    """The configured provider's fingerprint and group claim name."""
    from src.auth.oidc_backend import get_oidc_config
    from src.auth.saml_backend import resolve_saml_metadata, saml_groups_attribute

    if backend == "oidc":
        oidc = get_oidc_config(overlay)
        if not oidc:
            return None
        source, claim = [oidc["issuer"], oidc["client_id"]], oidc["groups_claim"]
    else:
        metadata = resolve_saml_metadata(overlay)
        if not any(metadata):
            return None
        source, claim = list(metadata), saml_groups_attribute(overlay)
    digest = hashlib.sha256(json.dumps([backend, *source]).encode()).hexdigest()
    return digest, claim


async def login_attributes(
    db: AsyncSession, identity: UserIdentity, token_claims: dict, previous_attributes: dict | None,
) -> dict | None:
    """Bind the account to its LDAP entry and save the groups released at sign-in."""
    from src.auth.chain import ldap_backend_enabled
    from src.auth.oidc_backend import normalize_oidc_groups

    previous = previous_attributes or {}
    previous_id = previous.get("ldap_entry_id")
    previous_provider = previous.get("ldap_provider")
    if not previous_id and not previous_provider and not ldap_backend_enabled():
        return None
    provider = _provider(await read_sso_overlay(db), identity.source_backend)
    try:
        entry = await LdapAuthBackend().lookup_entry(identity.email)
    except DirectoryAccountDisabled:
        raise HTTPException(status_code=401, detail="Invalid credentials") from None
    if (not provider or not entry or not entry.directory_id
            or (previous_id and previous_id != entry.directory_id)
            or (previous_provider and previous_provider != provider[0])):
        raise HTTPException(status_code=403, detail="Account linking requires the same verified directory identity.")
    fingerprint, claim = provider
    signed = identity.raw_claims.get(claim)
    released = normalize_oidc_groups(signed) if identity.source_backend == "oidc" else signed
    groups = list(identity.groups) if released == identity.groups else []
    token_claim = token_claims.get(claim)
    shape = "scalar" if isinstance(token_claim, str) else "list" if isinstance(token_claim, list) else None
    return {
        "ldap_entry_id": entry.directory_id,
        "ldap_provider": fingerprint,
        "ldap_group_claim": claim,
        "ldap_released_claims": {
            name: value for name, value in token_claims.items()
            if name != claim and value == identity.raw_claims.get(name) and isinstance(value, (str, list))
        },
        "ldap_released_groups": groups,
        "ldap_released_group_claim": shape,
    }


def _common_name(dn: str) -> str | None:
    if _parse_dn is None:
        return None
    try:
        first = _parse_dn(dn)[0]
    except (_InvalidDn, IndexError, ValueError):
        return None
    return first[1] if first[0].casefold() == "cn" else None


async def lookup_linked_user(db: AsyncSession, user: LocalUser) -> UserIdentity | None:
    """Current released groups of the bound entry; ``None`` when unverified.

    Raises ``DirectoryAccountDisabled`` when the entry is disabled or removed,
    whatever the provider configuration."""
    attributes = user.sso_token_attributes or {}
    released = attributes.get("ldap_released_claims") or {}
    entry = await LdapAuthBackend().lookup_linked_user(
        user.email, attributes["ldap_entry_id"], claims=tuple(released),
    )
    if entry is None:
        return None
    provider = _provider(await read_sso_overlay(db), user.auth_source)
    if provider is None or attributes.get("ldap_provider") != provider[0]:
        # The groups were released by a provider the tenant no longer uses.
        return None
    current = set(entry.groups) | {name for dn in entry.groups if (name := _common_name(dn))}
    claims = {}
    for name, signed in released.items():
        values = entry.raw_claims.get(name)
        if values and values == ([signed] if isinstance(signed, str) else signed):
            claims[name] = signed
    claim, shape = attributes.get("ldap_group_claim"), attributes.get("ldap_released_group_claim")
    released_groups = attributes.get("ldap_released_groups") or []
    groups = [group for group in released_groups if group in current] if claim == provider[1] else []
    if claim == provider[1] and shape == "scalar" and groups:
        claims[claim] = groups[0]
    elif claim == provider[1] and shape == "list":
        claims[claim] = groups
    return UserIdentity(email=user.email, source_backend=user.auth_source, groups=groups, raw_claims=claims)
