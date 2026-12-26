"""Translate standard Tessallite measures into LookML blocks."""
from __future__ import annotations

from typing import Any

from shared.connector_qualify import safe_ident

from .common import lookml_identifier, lookml_string

_AGGREGATIONS = {
    "sum": "sum",
    "avg": "average",
    "average": "average",
    "min": "min",
    "max": "max",
    "count": "count",
    "count_distinct": "count_distinct",
}

_VALUE_FORMATS = {
    # Tessallite's generic currency tokens do not carry an ISO currency.
    # Preserve numeric precision without inventing a currency symbol.
    "currency": "decimal_2",
    "currency_0dp": "decimal_0",
    "percent": "percent_0",
    "percent_0dp": "percent_0",
    "percent_2dp": "percent_2",
    "integer": "decimal_0",
    "decimal_0dp": "decimal_0",
    "decimal_2dp": "decimal_2",
}


class UnsupportedMeasureError(ValueError):
    """Raised when a standard measure cannot be mapped without semantic loss."""


def measure_type(aggregation: str) -> str:
    try:
        return _AGGREGATIONS[aggregation.lower()]
    except KeyError as exc:
        raise UnsupportedMeasureError(
            f"Unsupported Tessallite aggregation {aggregation!r}; "
            f"supported values are {', '.join(sorted(_AGGREGATIONS))}"
        ) from exc


def value_format_name(format_token: object) -> str | None:
    if format_token is None or str(format_token).strip() == "":
        return None
    token = str(format_token).lower()
    return _VALUE_FORMATS.get(token, str(format_token))


def _type_and_sql(lookml_type: str, field_name: str) -> tuple[str, str]:
    """LookML type and SQL that keep the Tessallite aggregation's meaning.

    A Tessallite ``count`` is ``COUNT(column)``: it counts the rows whose
    column is not NULL. LookML ``type: count`` ignores ``sql`` and counts
    rows, so it is never emitted. The caller emits a count only on a fact
    table's view, the base of its explore, whose rows no join repeats.
    """
    column = f"${{TABLE}}.{safe_ident(field_name)}"
    if lookml_type == "count":
        return "number", f"COUNT({column})"
    return lookml_type, column


def emit_measure(
    measure: dict[str, Any],
    aggregation: str,
    operand: str,
    *,
    drill_fields: list[str] | None = None,
) -> list[str]:
    """Return the LookML lines of one measure.

    The operand is a published field name.
    """
    name = lookml_identifier(str(measure["name"]))
    lookml_type, sql = _type_and_sql(aggregation, operand)
    lines = [f"  measure: {name} {{", f"    type: {lookml_type}", f"    sql: {sql} ;;"]
    if measure.get("display_name"):
        lines.append(f"    label: {lookml_string(str(measure['display_name']))}")
    if measure.get("description"):
        lines.append(f"    description: {lookml_string(str(measure['description']))}")
    format_name = value_format_name(measure.get("format"))
    if format_name:
        lines.append(f"    value_format_name: {format_name}")
    if drill_fields:
        lines.append(f"    drill_fields: [{', '.join(drill_fields)}]")
    lines.append("  }")
    return lines
