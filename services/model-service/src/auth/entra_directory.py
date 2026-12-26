"""Live Microsoft Entra directory authority for PAT sessions."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth.backend import UserIdentity
from shared.config.settings import get_settings
from shared.db.models import LocalUser
from src.auth.directory_account import DirectoryAccountDisabled, DirectoryBindingRequired

logger = logging.getLogger(__name__)

_LOGIN = "https://login.microsoftonline.com"
_GRAPH = "https://graph.microsoft.com/v1.0"
# Leave time for model-service to answer the upstream session check.
_DIRECTORY_TIMEOUT_SECONDS = 4
_MAX_MEMBERSHIP_PAGES = 16
_SAML_ID = "http://schemas.microsoft.com/identity/claims/"
_SAML_GROUPS = "http://schemas.microsoft.com/ws/2008/06/identity/claims/groups"
GROUP_CLAIMS = {"oidc": "groups", "saml": _SAML_GROUPS}
_PROFILE_FIELDS = ("department", "jobTitle")
_ADDITIONAL_PROFILE_FIELDS = {"companyName", "employeeId", "officeLocation", "city", "country"}
_DIRECTORY_EXTENSION = re.compile(r"extension_[0-9a-fA-F]{32}_[A-Za-z][A-Za-z0-9_]*")
_RESERVED_CLAIMS = {
    "oid", "tid", "sub", "scope", "scp", f"{_SAML_ID}objectidentifier", f"{_SAML_ID}tenantid",
    *GROUP_CLAIMS.values(),
}
_SAML_METADATA = re.compile(
    r"https://(?:login\.microsoftonline\.com|login\.windows\.net)/([^/]+)/"
    r"federationmetadata/2007-06/federationmetadata\.xml\?appid=([^&]+)",
    re.IGNORECASE,
)


class DirectoryCredentials(BaseModel):
    directory_id: UUID
    graph_client_id: UUID
    graph_client_secret: SecretStr
    oidc_client_id: UUID | None = None
    saml_app_id: UUID | None = None
    profile_claims: dict[str, str] = Field(default_factory=dict)

    def login_app(self, backend: str) -> UUID | None:
        return self.oidc_client_id if backend == "oidc" else self.saml_app_id

    def profile_fields(self) -> dict[str, str]:
        return {**dict(zip(_PROFILE_FIELDS, _PROFILE_FIELDS)), **self.profile_claims}


def _credentials(tenant_id: str) -> DirectoryCredentials | None:
    raw = get_settings().AUTH_ENTRA_PAT_DIRECTORIES.get_secret_value()
    if not raw:
        return None
    try:
        tenants = json.loads(raw)
        if not isinstance(tenants, dict) or tenant_id not in tenants:
            return None
        config = DirectoryCredentials.model_validate(tenants[tenant_id])
        if (
            not config.graph_client_secret.get_secret_value()
            or config.graph_client_id in (config.oidc_client_id, config.saml_app_id)
            or any(
                isinstance(other, dict)
                and _same_client(other.get("graph_client_id"), config.graph_client_id)
                for slug, other in tenants.items() if slug != tenant_id
            )
        ):
            raise ValueError("Expected a dedicated Graph application")
        if any(
            not claim or claim in _RESERVED_CLAIMS or claim in _PROFILE_FIELDS
            or (field not in _ADDITIONAL_PROFILE_FIELDS and not _DIRECTORY_EXTENSION.fullmatch(field))
            for claim, field in config.profile_claims.items()
        ):
            raise ValueError("Invalid Graph profile mapping")
        return config
    except ValueError:
        logger.warning("Invalid Entra PAT directory configuration")
        return None


def _same_client(value: object, client_id: UUID) -> bool:
    try:
        return isinstance(value, str) and UUID(value) == client_id
    except ValueError:
        return False


def _uuid(value: object) -> UUID:
    if not isinstance(value, str):
        raise ValueError("Expected a directory object ID")
    identifier = UUID(value)
    if str(identifier) != value.lower():
        raise ValueError("Expected a canonical directory object ID")
    return identifier


def _metadata_app(url: str) -> tuple[UUID, UUID] | None:
    match = _SAML_METADATA.fullmatch(url)
    if match is None:
        return None
    try:
        return _uuid(match[1]), _uuid(match[2])
    except ValueError:
        return None


def _binding(directory: UUID, app: UUID, account: UUID) -> str:
    return f"entra:{directory}:{app}:{account}"


def oidc_directory_link(issuer: str, client_id: str, claims: dict) -> str | None:
    """Called only after the ID token's signature, issuer and audience checks."""
    try:
        directory = _uuid(claims.get("tid"))
        if issuer == f"{_LOGIN}/{directory}/v2.0":
            return _binding(directory, _uuid(client_id), _uuid(claims.get("oid")))
    except ValueError:
        pass
    return None


def saml_directory_link(metadata_url: str, entity_id: str, attrs: dict) -> str | None:
    """Called only with attributes from the validated, signed assertion."""
    provider = _metadata_app(metadata_url)
    if provider is None:
        return None
    directory, app = provider
    if entity_id != f"https://sts.windows.net/{directory}/":
        return None
    asserted_directory = attrs.get(f"{_SAML_ID}tenantid")
    account_ids = attrs.get(f"{_SAML_ID}objectidentifier")
    if asserted_directory != [str(directory)] or not isinstance(account_ids, list) or len(account_ids) != 1:
        return None
    try:
        return _binding(directory, app, _uuid(account_ids[0]))
    except ValueError:
        return None


def _linked_account(config: DirectoryCredentials, backend: str, link: object) -> UUID | None:
    app = config.login_app(backend)
    if app is None or not isinstance(link, str):
        return None
    try:
        account = _uuid(link.rsplit(":", 1)[-1])
    except ValueError:
        return None
    return account if link == _binding(config.directory_id, app, account) else None


def login_attributes(
    tenant_id: str, identity: UserIdentity, token_claims: dict, previous_attributes: dict | None,
) -> dict | None:
    """Save a verified link and the signed release scope for later live checks."""
    from src.auth.oidc_backend import normalize_oidc_groups

    config = _credentials(tenant_id)
    backend = identity.source_backend
    if config is None or _linked_account(config, backend, identity.directory_id) is None:
        # Keep the account link, but retire claims the new sign-in could not verify.
        link = (previous_attributes or {}).get("entra_link")
        return {"entra_link": link} if link else None
    group_claim = GROUP_CLAIMS[backend]
    claim_names = (
        ("oid", "tid", group_claim) if backend == "oidc"
        else (f"{_SAML_ID}objectidentifier", f"{_SAML_ID}tenantid", group_claim)
    )
    groups = []
    signed_groups = identity.raw_claims.get(group_claim)
    if backend == "oidc":
        signed_groups = normalize_oidc_groups(signed_groups)
    if signed_groups == identity.groups:
        for group in identity.groups:
            try:
                _uuid(group)
            except ValueError:
                continue
            groups.append(group)
    return {
        "entra_link": identity.directory_id,
        "entra_released_groups": groups,
        "entra_released_claims": [name for name in claim_names if name in token_claims],
        "entra_released_profile": {
            name: token_claims[name] for name in config.profile_fields() if name in token_claims
        },
        "entra_released_profile_fields": {
            name: field for name, field in config.profile_claims.items() if name in token_claims
        },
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
    from src.auth.sso_overlay import read_sso_overlay

    overlay = await read_sso_overlay(db)
    if backend == "saml":
        matched = _metadata_app(saml_metadata_url(overlay)) == (config.directory_id, config.saml_app_id)
        return matched, saml_groups_attribute(overlay) == _SAML_GROUPS
    oidc = get_oidc_config(overlay)
    matched = bool(
        oidc and oidc["issuer"] == f"{_LOGIN}/{config.directory_id}/v2.0"
        and oidc["client_id"].lower() == str(config.oidc_client_id)
    )
    return matched, bool(oidc and oidc["groups_claim"] == "groups")


def _json_object(response: httpx.Response) -> dict:
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict):
        raise ValueError("Expected a Graph response object")
    return body


async def _group_ids(client: httpx.AsyncClient, user_url: str, headers: dict) -> set[UUID]:
    path = f"{user_url}/transitiveMemberOf"
    # Use the standard relationship read. Graph's advanced query index can
    # lag a membership change the next PAT request needs to see.
    url = path
    groups: set[UUID] = set()
    for _ in range(_MAX_MEMBERSHIP_PAGES):
        page = _json_object(await client.get(url, headers=headers))
        members = page.get("value")
        if not isinstance(members, list):
            raise ValueError("Expected a Graph membership list")
        for member in members:
            if not isinstance(member, dict) or not isinstance(member.get("@odata.type"), str):
                raise ValueError("Expected a typed membership")
            if member["@odata.type"] == "#microsoft.graph.group":
                groups.add(_uuid(member.get("id")))
        next_url = page.get("@odata.nextLink")
        if next_url is None:
            return groups
        # Graph supplies pagination as an absolute URL. Keep the credential
        # on the same resource and never follow redirects.
        if not isinstance(next_url, str) or not next_url.startswith(f"{path}?"):
            raise ValueError("Invalid Graph pagination URL")
        url = next_url
    raise ValueError("Graph membership lookup exceeded its page budget")


async def lookup_linked_user(
    db: AsyncSession, tenant_id: str, user: LocalUser, *, check_memberships: bool,
) -> UserIdentity | None:
    """Read fresh Graph membership and supported profile claims for this account.

    Raises ``DirectoryAccountDisabled`` when Graph reports the account disabled
    or no longer present."""
    config = _credentials(tenant_id)
    if config is None:
        return None
    backend = user.auth_source
    attributes = user.sso_token_attributes or {}
    account = _linked_account(config, backend, attributes.get("entra_link"))
    matched, groups_match = await _provider_matches(db, config, backend)
    if not matched:
        return None
    if account is None:
        raise DirectoryBindingRequired

    candidates = (attributes.get("entra_released_groups") or []) if check_memberships else []
    released_profile = attributes.get("entra_released_profile") or {}
    released_fields = attributes.get("entra_released_profile_fields") or {}
    profile_fields = {
        name: field for name, field in config.profile_fields().items()
        if name in released_profile and (name in _PROFILE_FIELDS or released_fields.get(name) == field)
    }
    try:
        async with (
            asyncio.timeout(_DIRECTORY_TIMEOUT_SECONDS),
            httpx.AsyncClient(follow_redirects=False, trust_env=False) as client,
        ):
            token = _json_object(await client.post(
                f"{_LOGIN}/{config.directory_id}/oauth2/v2.0/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": str(config.graph_client_id),
                    "client_secret": config.graph_client_secret.get_secret_value(),
                    "scope": "https://graph.microsoft.com/.default",
                },
            )).get("access_token")
            if not isinstance(token, str) or not token:
                raise ValueError("Missing Graph access token")
            headers = {"Authorization": f"Bearer {token}"}
            user_url = f"{_GRAPH}/users/{account}"
            response = await client.get(
                user_url, headers=headers,
                params={"$select": ",".join(("id", "accountEnabled", *sorted(set(profile_fields.values()))))},
            )
            if response.status_code == 404:
                raise DirectoryAccountDisabled
            profile = _json_object(response)
            if _uuid(profile.get("id")) != account:
                return None
            if profile.get("accountEnabled") is False:
                raise DirectoryAccountDisabled
            if profile.get("accountEnabled") is not True:
                return None
            if not groups_match:
                return None
            memberships = await _group_ids(client, user_url, headers) if candidates else set()
            groups = [group for group in candidates if _uuid(group) in memberships]
    except (httpx.HTTPError, TimeoutError, ValueError):
        logger.warning("Entra PAT directory verification unavailable")
        return None

    if backend == "oidc":
        claims = {"oid": str(account), "tid": str(config.directory_id), "groups": groups}
    else:
        claims = {
            f"{_SAML_ID}objectidentifier": [str(account)],
            f"{_SAML_ID}tenantid": [str(config.directory_id)],
            _SAML_GROUPS: groups,
        }
    released = frozenset(attributes.get("entra_released_claims") or [])
    claims = {name: value for name, value in claims.items() if name in released}
    for name, field in profile_fields.items():
        value = profile.get(field)
        if isinstance(value, str):
            claim = value if backend == "oidc" else [value]
            if released_profile.get(name) == claim:
                claims[name] = claim
    return UserIdentity(
        email=user.email, source_backend=backend, groups=groups,
        raw_claims=claims,
    )
