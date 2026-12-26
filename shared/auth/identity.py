"""Canonical auth identity helpers."""
from __future__ import annotations

import hashlib
import json

from sqlalchemy import func


def canonical_email(value: str) -> str:
    return (value or "").strip().lower()


def canonical_user_identity(value: str) -> str:
    identity = (value or "").strip()
    if "@" in identity and not identity.startswith("service:"):
        return identity.lower()
    return identity


def embed_user_identity(tenant_id: str, subject: str) -> str:
    """Stable ownership key, separate from the caller-supplied display label.

    Hash both components to keep arbitrary labels within persisted identity
    limits and prevent separators in a label from changing the tenant scope.
    """
    scope = json.dumps([tenant_id, canonical_user_identity(subject)], ensure_ascii=False)
    return "embed:" + hashlib.sha256(scope.encode("utf-8")).hexdigest()


def is_service_identity(value: str) -> bool:
    """True when *value* denotes an internal service principal.

    A service principal's canonical identity is always ``service:<principal>``
    (see CurrentServiceUser / create_service_access_token); it is never a human
    email. Embed principals use the separate ``embed:`` namespace and are still
    rejected at management route gates, not by this service-only string check.
    """
    return canonical_user_identity(value).startswith("service:")


def user_identity_matches(column, identity: str):
    canonical = canonical_user_identity(identity)
    if "@" in canonical and not canonical.startswith("service:"):
        return func.lower(column) == canonical
    return column == canonical
