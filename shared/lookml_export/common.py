"""Shared LookML emitter helpers."""
from __future__ import annotations

import re
from typing import Any

_NON_IDENTIFIER = re.compile(r"[^a-z0-9_]+")
_MULTIPLE_UNDERSCORES = re.compile(r"_+")


def explicitly_hidden_column(column: dict[str, Any]) -> bool:
    """Only automatically hidden join keys remain queryable by the adapter."""
    return bool(column.get("is_hidden") and column.get("hidden_reason") != "join")


def lookml_identifier(value: str) -> str:
    """Return a stable lowercase LookML identifier."""
    identifier = _NON_IDENTIFIER.sub("_", str(value).lower())
    identifier = _MULTIPLE_UNDERSCORES.sub("_", identifier).strip("_")
    if not identifier:
        raise ValueError(f"Cannot produce a LookML identifier from {value!r}")
    if identifier[0].isdigit():
        identifier = f"field_{identifier}"
    return identifier


def lookml_string(value: str) -> str:
    escaped = (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )
    return f'"{escaped}"'


def semantic_relation(model_slug: str, table_alias: str) -> str:
    """Relation convention shared with the Postgres gateway integration."""
    return f"public.{lookml_identifier(model_slug)}__{lookml_identifier(table_alias)}"
