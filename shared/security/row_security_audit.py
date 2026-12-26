"""Row-security attribute sources (Bug-6034).

Status: active.

The single definition of the attribute sources a row-security rule may read.
The CRUD schema (``shared/schemas/domains/aggregates_security.py``, which
also validates imported rules) and the predicate compiler import these values
rather than re-declaring them, so a new source is added here once. This module imports only the standard library, so
every consumer can import it without a cycle.
"""
from __future__ import annotations

# The safe default source (also the DB column server_default).
DEFAULT_ATTRIBUTE_SOURCE = "jwt_role"

# Sources that require an explicit claim name to resolve a subject at runtime.
ROW_SECURITY_CLAIM_SOURCES: frozenset[str] = frozenset({"saml_claim", "oidc_scope"})

ROW_SECURITY_VALID_SOURCES: frozenset[str] = frozenset(
    {DEFAULT_ATTRIBUTE_SOURCE, "idp_group", *ROW_SECURITY_CLAIM_SOURCES}
)


__all__ = [
    "ROW_SECURITY_VALID_SOURCES",
    "ROW_SECURITY_CLAIM_SOURCES",
    "DEFAULT_ATTRIBUTE_SOURCE",
]
