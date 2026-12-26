"""Read legacy dimension-filter keys at storage and document boundaries."""
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

# Marks a stored key the identity conversion could not tie to one dimension.
UNRESOLVED_DIMENSION_FILTER_PREFIX = "unresolved dimension: "


def legacy_dimension_filter_keys(
    dimensions: Iterable[Mapping[str, Any]],
) -> dict[str, str | None]:
    """Index exact legacy names, preserving ambiguous names as unresolved."""
    rows = [row for row in dimensions if row.get("name") and row.get("id")]
    folded = Counter(row["name"].lower() for row in rows)
    return {
        row["name"]: str(row["id"]) if folded[row["name"].lower()] == 1 else None
        for row in rows
    }


def convert_legacy_dimension_filter_keys(
    filters: Mapping[str, Any],
    names: Mapping[str, str | None],
    *,
    preserve_unresolved: bool = False,
) -> dict[str, Any]:
    """Change keys without interpreting or dropping authored filter values."""
    targets = {
        key: key if key.startswith("@") else names.get(key)
        for key in filters
    }
    counts = Counter(targets.values())
    result = {}
    for key, value in filters.items():
        target = targets[key]
        if target is None or counts[target] != 1:
            if not preserve_unresolved:
                raise ValueError(f"default filter on {key!r} has no unique dimension identity")
            # Kept for a modeller to repair. A non-UUID can never bind, even
            # when the old spelling happened to be another dimension's UUID.
            target = f"{UNRESOLVED_DIMENSION_FILTER_PREFIX}{key}"
        result[target] = value
    return result


PERSONA_FILTER_ID_SNAPSHOT_VERSION = 19


def normalise_snapshot_persona_filter_keys(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Upgrade the filter references in a legacy snapshot copy."""
    if int(snapshot.get("schema_version", 1)) >= PERSONA_FILTER_ID_SNAPSHOT_VERSION or not snapshot.get("personas"):
        return snapshot
    names = legacy_dimension_filter_keys(snapshot.get("dimensions") or [])
    personas = []
    for row in snapshot["personas"]:
        filters = row.get("default_filters")
        if isinstance(filters, dict):
            filters = convert_legacy_dimension_filter_keys(filters, names, preserve_unresolved=True)
            row = {**row, "default_filters": filters}
        personas.append(row)
    return {**snapshot, "schema_version": PERSONA_FILTER_ID_SNAPSHOT_VERSION, "personas": personas}
