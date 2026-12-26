"""
Attribute name uniqueness resolver.

Mirrors the frontend ``resolveUniqueName`` in ClassificationTab.tsx exactly.
Any change to the priority rules must be applied to both.
"""
from __future__ import annotations

from shared.schemas.domains.dimensions_measures import FIELD_NAME_MAX_LENGTH


def _prefixed_name(prefix: str, separator: str, column: str) -> str:
    prefix = prefix[:FIELD_NAME_MAX_LENGTH - len(separator) - 1]
    return f"{prefix}{separator}{column}"[:FIELD_NAME_MAX_LENGTH]


def resolve_unique_name(
    col_name: str,
    alias: str,
    physical_name: str,
    taken: set[str],
) -> str:
    """Return the first available unique name for *col_name*.

    Priority:
      1. col_name                         (bare column name)
      2. {alias}_{col_name}               (alias prefix — takes priority)
      3. {physical_name}_{col_name}       (physical table name prefix)
      4. {alias}_2_{col_name}, {alias}_3_{col_name}, …   (sequential)

    Candidates fit the field name limit before collision checking. Numbered
    candidates preserve the number even when the alias takes most of the name.

    ``taken`` must contain lowercase names already in use.  It is **not**
    mutated by this function; the caller is responsible for reserving the
    returned name after each call when processing a batch.
    """
    candidates = [
        col_name[:FIELD_NAME_MAX_LENGTH],
        _prefixed_name(alias, "_", col_name),
        _prefixed_name(physical_name, "_", col_name),
    ]
    for name in candidates:
        if name.lower() not in taken:
            return name
    n = 2
    while True:
        name = _prefixed_name(alias, f"_{n}_", col_name)
        if name.lower() not in taken:
            return name
        n += 1
