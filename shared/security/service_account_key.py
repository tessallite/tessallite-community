"""The sign-in addresses inside an uploaded BigQuery service-account key file.

A key file names the address its signed assertion is posted to. The file is
uploaded by a user, so a key whose addresses are not Google's is refused where
it is stored, imported or used.
"""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlparse


def parse_service_account_info(credentials: dict | None, *, allow_empty: bool = False) -> Any:
    """Unpack nested, flat or JSON-string key data; admission stays with callers."""
    info = (credentials or {}).get("service_account_json", credentials)
    if allow_empty and info in (None, ""):
        return None
    return json.loads(info) if isinstance(info, str) else info


class ServiceAccountKeyError(ValueError):
    """A service-account key file names an address that is not Google's."""


def _normalise(host: str) -> str:
    return (host or "").strip().strip("[]").rstrip(".").lower()


_SERVICE_ACCOUNT_URL_FIELDS = (
    "token_uri", "auth_uri", "auth_provider_x509_cert_url",
    "client_x509_cert_url",
)
# Not a URL but a bare domain: google-auth reads it from the key file and
# derives service addresses from it, so it is checked the same way.
_SERVICE_ACCOUNT_DOMAIN_FIELDS = ("universe_domain",)
_ALLOWED_SERVICE_ACCOUNT_HOSTS = frozenset({
    "oauth2.googleapis.com",
    "accounts.google.com",
    "www.googleapis.com",
    "googleapis.com",
    "sts.googleapis.com",
})


def assert_service_account_endpoints_allowed(sa_info: dict | None) -> None:
    """Refuse a service-account credential that points its OAuth endpoints
    somewhere other than Google.

    There is exactly one legitimate set of addresses here, and no deployment
    has a reason to change them. This is a check of an uploaded credential
    file; it is not a check of a source database address, which is tried as
    given.
    """
    if not isinstance(sa_info, dict):
        return
    for field in _SERVICE_ACCOUNT_URL_FIELDS:
        raw = sa_info.get(field)
        if raw is None or raw == "":
            continue
        if not isinstance(raw, str):
            # A list or object here is not something the Google tooling emits.
            raise ServiceAccountKeyError(
                f"The service-account key's '{field}' must be a string URL, "
                f"got {type(raw).__name__}."
            )
        parsed = urlparse(raw.strip())
        if parsed.scheme not in ("https", ""):
            raise ServiceAccountKeyError(
                f"The service-account key's '{field}' must use https, "
                f"got {parsed.scheme or 'no scheme'!r}."
            )
        host = _normalise(parsed.hostname or "")
        if not host:
            raise ServiceAccountKeyError(
                f"The service-account key's '{field}' has no hostname."
            )
        if host in _ALLOWED_SERVICE_ACCOUNT_HOSTS:
            continue
        if host.endswith(".googleapis.com") or host.endswith(".google.com"):
            continue
        raise ServiceAccountKeyError(
            f"The service-account key's '{field}' points at '{host}', which is "
            "not a Google OAuth endpoint. Upload the key file exactly as "
            "Google issued it."
        )

    for field in _SERVICE_ACCOUNT_DOMAIN_FIELDS:
        raw = sa_info.get(field)
        if raw is None or raw == "":
            continue
        if not isinstance(raw, str):
            raise ServiceAccountKeyError(
                f"The service-account key's '{field}' must be a string."
            )
        domain = _normalise(raw)
        if domain not in ("googleapis.com", "google.com") and not (
            domain.endswith(".googleapis.com") or domain.endswith(".google.com")
        ):
            raise ServiceAccountKeyError(
                f"The service-account key's '{field}' is '{domain}', which is "
                "not a Google service domain. Upload the key file exactly as "
                "Google issued it."
            )
