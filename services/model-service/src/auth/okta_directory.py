"""Live Okta directory verification for personal access token sessions."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from uuid import uuid4

import httpx
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from jose import jwt
from jose.exceptions import JOSEError
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth.backend import UserIdentity
from shared.config.settings import get_settings
from shared.db.models import LocalUser
from src.auth.directory_account import DirectoryAccountDisabled, DirectoryBindingRequired
from src.auth.sso_overlay import read_sso_overlay

logger = logging.getLogger(__name__)

_USER_ID_CLAIM = "okta_user_id"
_USER_ID = re.compile(r"00u[A-Za-z0-9]{1,61}")
_ORG = re.compile(r"https://[a-z0-9-]+\.(?:okta\.com|okta-emea\.com|oktapreview\.com|okta-gov\.com)")
_DIRECTORY_TIMEOUT_SECONDS = 4
_MAX_MEMBERSHIP_PAGES = 16
# Okta user states of an account an administrator has suspended or
# deactivated. Other states that are not ACTIVE (locked out, password expired,
# recovery, staged) only withhold directory groups.
_DISABLED_STATUSES = frozenset({"SUSPENDED", "DEPROVISIONED"})


class DirectoryCredentials(BaseModel):
    org_url: str
    service_client_id: str
    service_key_id: str
    service_private_key: SecretStr
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_groups_claim: str = "groups"
    saml_metadata_url: str = ""
    saml_entity_id: str = ""
    saml_groups_attribute: str = "groups"
    groups_by_id: dict[str, str] = Field(default_factory=dict)
    profile_claims: dict[str, str] = Field(default_factory=dict)

    def group_claim(self, backend: str) -> str:
        return self.oidc_groups_claim if backend == "oidc" else self.saml_groups_attribute

    def binding(self, backend: str, account: str) -> str:
        if backend == "oidc" and self.oidc_client_id:
            return _binding(self.oidc_issuer, self.oidc_client_id, account)
        if backend == "saml" and self.saml_entity_id:
            return _binding(self.saml_metadata_url, self.saml_entity_id, account)
        return ""


def _credentials(tenant_id: str) -> DirectoryCredentials | None:
    raw = get_settings().AUTH_OKTA_PAT_DIRECTORIES.get_secret_value()
    if not raw:
        return None
    try:
        tenants = json.loads(raw)
        if not isinstance(tenants, dict) or tenant_id not in tenants:
            return None
        config = DirectoryCredentials.model_validate(tenants[tenant_id])
        if (
            not _ORG.fullmatch(config.org_url)
            or not config.service_client_id
            or not config.service_key_id
            or not config.service_private_key.get_secret_value()
            or config.service_client_id == config.oidc_client_id
            or any(
                isinstance(other, dict) and (
                    other.get("service_client_id") == config.service_client_id
                    or other.get("service_private_key") == config.service_private_key.get_secret_value()
                )
                for slug, other in tenants.items() if slug != tenant_id
            )
        ):
            raise ValueError("Expected a dedicated Okta service application and key")
        if config.oidc_client_id and not re.fullmatch(
            rf"{re.escape(config.org_url)}(?:/oauth2/[A-Za-z0-9_-]+)?", config.oidc_issuer,
        ):
            raise ValueError("OIDC issuer must belong to the configured Okta org")
        if config.saml_entity_id and not re.fullmatch(
            rf"{re.escape(config.org_url)}/app/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+/sso/saml/metadata",
            config.saml_metadata_url,
        ):
            raise ValueError("SAML metadata must belong to the configured Okta org")
        if (
            len(set(config.groups_by_id.values())) != len(config.groups_by_id)
            or not all(key and name for key, name in config.groups_by_id.items())
            or any(
                not claim or claim in {"scope", "scp", "sub", _USER_ID_CLAIM,
                                       config.oidc_groups_claim, config.saml_groups_attribute}
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", field)
                for claim, field in config.profile_claims.items()
            )
            or any(claim in {"", "scope", "scp", "sub", _USER_ID_CLAIM}
                   for claim in (config.oidc_groups_claim, config.saml_groups_attribute))
        ):
            raise ValueError("Invalid Okta directory claim mapping")
        return config
    except ValueError:
        logger.warning("Invalid Okta PAT directory configuration")
        return None


def _binding(provider: str, application: str, account: str) -> str:
    return "okta:" + json.dumps([provider, application, account], separators=(",", ":"))


def oidc_directory_link(issuer: str, client_id: str, claims: dict) -> str | None:
    org, custom, _ = issuer.partition("/oauth2/")
    account = claims.get(_USER_ID_CLAIM if custom else "sub")
    if isinstance(account, str) and _USER_ID.fullmatch(account) and _ORG.fullmatch(org):
        return _binding(issuer, client_id, account)
    return None


def saml_directory_link(metadata_url: str, entity_id: str, attrs: dict) -> str | None:
    accounts = attrs.get(_USER_ID_CLAIM)
    if (
        isinstance(accounts, list) and len(accounts) == 1 and isinstance(accounts[0], str)
        and _USER_ID.fullmatch(accounts[0]) and entity_id and "/app/" in metadata_url
        and _ORG.fullmatch(metadata_url.split("/app/", 1)[0])
    ):
        return _binding(metadata_url, entity_id, accounts[0])
    return None


def _linked_account(config: DirectoryCredentials, backend: str, link: object) -> str | None:
    if not isinstance(link, str) or not link.startswith("okta:"):
        return None
    try:
        _, _, account = json.loads(link.removeprefix("okta:"))
    except (TypeError, ValueError):
        return None
    if isinstance(account, str) and _USER_ID.fullmatch(account) and config.binding(backend, account) == link:
        return account
    return None


def login_attributes(
    tenant_id: str, identity: UserIdentity, token_claims: dict, previous_attributes: dict | None,
) -> dict | None:
    from src.auth.oidc_backend import normalize_oidc_groups

    config = _credentials(tenant_id)
    backend = identity.source_backend
    if config is None or _linked_account(config, backend, identity.directory_id) is None:
        link = (previous_attributes or {}).get("okta_link")
        return {"okta_link": link} if link else None
    claim = config.group_claim(backend)
    signed_groups = identity.raw_claims.get(claim)
    if backend == "oidc":
        signed_groups = normalize_oidc_groups(signed_groups)
    groups = set(identity.groups) if signed_groups == identity.groups else set()
    released_claim = token_claims.get(claim)
    claim_shape = None
    if isinstance(released_claim, str) and backend == "oidc":
        claim_shape = "scalar"
    elif isinstance(released_claim, list):
        claim_shape = "list"
    return {
        "okta_link": identity.directory_id,
        "okta_group_claim": claim,
        "okta_released_groups": {key: name for key, name in config.groups_by_id.items() if name in groups},
        "okta_released_claims": {name: token_claims[name] for name in config.profile_claims if name in token_claims},
        "okta_released_profile_fields": {
            name: field for name, field in config.profile_claims.items() if name in token_claims
        },
        "okta_released_group_claim": claim_shape,
    }


async def configured_for(db: AsyncSession, tenant_id: str, backend: str) -> bool:
    config = _credentials(tenant_id)
    if config is None:
        return False
    matched, _ = await _provider_matches(db, config, backend)
    return matched


async def _provider_matches(
    db: AsyncSession, config: DirectoryCredentials, backend: str,
) -> tuple[bool, bool]:
    """Check provider identity separately from its group release configuration."""
    from src.auth.oidc_backend import get_oidc_config
    from src.auth.saml_backend import saml_groups_attribute, saml_metadata_url

    overlay = await read_sso_overlay(db)
    if backend == "saml":
        matched = saml_metadata_url(overlay) == config.saml_metadata_url
        return matched, saml_groups_attribute(overlay) == config.saml_groups_attribute
    oidc = get_oidc_config(overlay)
    matched = bool(oidc and (oidc["issuer"], oidc["client_id"]) == (config.oidc_issuer, config.oidc_client_id))
    return matched, bool(oidc and oidc["groups_claim"] == config.oidc_groups_claim)


def _response_json(response: httpx.Response) -> dict:
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict):
        raise ValueError("Expected an Okta response object")
    return body


async def _memberships(client: httpx.AsyncClient, path: str, headers: dict) -> dict[str, str | None]:
    url = f"{path}?limit=200"
    groups: dict[str, str | None] = {}
    for _ in range(_MAX_MEMBERSHIP_PAGES):
        page = await client.get(url, headers=headers)
        page.raise_for_status()
        members = page.json()
        if not isinstance(members, list):
            raise ValueError("Expected an Okta membership list")
        for member in members:
            group_id = member.get("id") if isinstance(member, dict) else None
            if not isinstance(group_id, str) or not group_id:
                raise ValueError("Missing Okta group ID")
            profile = member.get("profile")
            name = profile.get("name") if isinstance(profile, dict) else None
            groups[group_id] = name if isinstance(name, str) else None
        next_link = page.links.get("next")
        if next_link is None:
            return groups
        url = next_link["url"]
        if not url.startswith(f"{path}?"):
            raise ValueError("Invalid Okta membership pagination URL")
    raise ValueError("Okta membership lookup exceeded its page budget")


async def lookup_linked_user(
    db: AsyncSession, tenant_id: str, user: LocalUser, *, check_memberships: bool,
) -> UserIdentity | None:
    """Read fresh Okta membership and mapped profile claims for this account.

    Raises ``DirectoryAccountDisabled`` when Okta reports the account suspended,
    deactivated or no longer present."""
    config = _credentials(tenant_id)
    if config is None:
        return None
    backend = user.auth_source
    attributes = user.sso_token_attributes or {}
    account = _linked_account(config, backend, attributes.get("okta_link"))
    group_claim = config.group_claim(backend)
    matched, groups_match = await _provider_matches(db, config, backend)
    if not matched:
        return None
    if account is None:
        raise DirectoryBindingRequired

    released_groups = (attributes.get("okta_released_groups") or {}) if check_memberships else {}
    token_url = f"{config.org_url}/oauth2/v1/token"
    try:
        key = serialization.load_pem_private_key(config.service_private_key.get_secret_value().encode(), password=None)
        if not isinstance(key, RSAPrivateKey) or key.key_size < 2048:
            raise ValueError("Expected an RSA private key of at least 2048 bits")
        async with (
            asyncio.timeout(_DIRECTORY_TIMEOUT_SECONDS),
            httpx.AsyncClient(follow_redirects=False, trust_env=False) as client,
        ):
            assertion = jwt.encode(
                {"iss": config.service_client_id, "sub": config.service_client_id,
                 "aud": token_url, "exp": int(time.time()) + 60, "jti": str(uuid4())},
                key, algorithm="RS256",
                headers={"kid": config.service_key_id},
            )
            token = _response_json(await client.post(token_url, data={
                "grant_type": "client_credentials",
                "scope": "okta.users.read",
                "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                "client_assertion": assertion,
            })).get("access_token")
            if not isinstance(token, str) or not token:
                raise ValueError("Missing Okta access token")
            headers = {"Authorization": f"Bearer {token}"}
            user_url = f"{config.org_url}/api/v1/users/{account}"
            response = await client.get(user_url, headers=headers)
            if response.status_code == 404:
                raise DirectoryAccountDisabled
            user_data = _response_json(response)
            if user_data.get("id") != account:
                return None
            if user_data.get("status") in _DISABLED_STATUSES:
                raise DirectoryAccountDisabled
            if user_data.get("status") != "ACTIVE":
                return None
            if not groups_match or attributes.get("okta_group_claim") != group_claim:
                return None
            memberships = await _memberships(client, f"{user_url}/groups", headers) if released_groups else {}
    except (httpx.HTTPError, JOSEError, TimeoutError, TypeError, UnsupportedAlgorithm, ValueError):
        logger.warning("Okta PAT directory verification unavailable")
        return None

    groups = [
        name for key, name in released_groups.items()
        if key in memberships and name in (key, memberships[key]) and config.groups_by_id.get(key) == name
    ]
    claims = {}
    claim_shape = attributes.get("okta_released_group_claim")
    if claim_shape == "scalar" and groups:
        claims[group_claim] = groups[0]
    elif claim_shape == "list" or claim_shape is True:
        # Older OIDC releases recorded only presence. A name containing spaces
        # can match different row rules depending on the signed claim's shape.
        claims[group_claim] = (
            [name for name in groups if name.split() == [name]]
            if backend == "oidc" and claim_shape is True else groups
        )
    profile = user_data.get("profile")
    if isinstance(profile, dict):
        released_fields = attributes.get("okta_released_profile_fields") or {}
        for name, previous in (attributes.get("okta_released_claims") or {}).items():
            field = config.profile_claims.get(name)
            value = profile.get(field) if field and released_fields.get(name) == field else None
            if isinstance(value, str):
                claim = [value] if backend == "saml" else value
                if previous == claim:
                    claims[name] = claim
    return UserIdentity(email=user.email, source_backend=backend, groups=groups, raw_claims=claims)
