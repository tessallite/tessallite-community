"""Translate pocket predicate values across the validation and storage boundaries."""
from __future__ import annotations

from typing import Any


def predicate_value_json(predicate: dict[str, Any]) -> dict[str, Any]:
    if (escape := predicate.get("like_escape")) is not None:
        # Older readers only use "value". Keep escaped patterns separate
        # so they cannot be mistaken for ordinary LIKE during an upgrade.
        return {"pattern": predicate["value"], "like_escape": escape}
    return {"value": predicate.get("value")}


def predicate_values(data: dict[str, Any]) -> dict[str, Any]:
    if (escape := data.get("like_escape")) is not None:
        return {"value": data.get("pattern"), "like_escape": escape}
    return {"value": data.get("value")}


def stored_predicate(row: Any) -> dict[str, Any]:
    return {
        "column_name": row.column_name,
        "operator": row.operator,
        **predicate_values(row.value_json or {}),
    }


def population_predicates(pocket: Any) -> list[dict[str, Any]] | None:
    """The row slice a built pocket holds: its authored predicates plus the
    population filters (default filters, row security) recorded from its
    creator at refresh. None when that record is unproven or malformed; such a
    pocket can serve no query. The query router's pocket matcher and the
    optimizer's coverage planning both read a pocket's rows through this."""
    record = getattr(pocket, "population_predicates", None)
    if record is not None and (
        not isinstance(record, dict) or record.get("proven") is not True
        or not isinstance(record.get("predicates"), list)
        or any(
            not isinstance(item, dict)
            or not isinstance(item.get("column_name"), str)
            or not isinstance(item.get("operator"), str)
            or "value" not in item
            for item in record.get("predicates", [])
        )
    ):
        return None
    authored = [stored_predicate(p) for p in (pocket.predicates or [])]
    return authored + (record["predicates"] if record is not None else [])
