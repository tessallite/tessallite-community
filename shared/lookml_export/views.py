"""Emit LookML view files from table-scoped semantic metadata."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from shared.connector_qualify import safe_ident
from shared.schemas.measure_kinds import is_plain_physical_standard
from shared.semantic.graph_order import is_fact_table

from .common import explicitly_hidden_column, lookml_identifier, lookml_string, semantic_relation
from .measures import UnsupportedMeasureError, emit_measure, measure_type


class ViewEmissionError(ValueError):
    """Raised when a view would have ambiguous or invalid fields."""


@dataclass(frozen=True)
class EmittedView:
    name: str
    content: str
    field_names: frozenset[str]


def _dimension_type(column: dict[str, Any]) -> str:
    data_type = str(column.get("data_type") or "").lower()
    if "bool" in data_type:
        return "yesno"
    if any(token in data_type for token in ("int", "numeric", "decimal", "number", "float", "double")):
        return "number"
    if "date" in data_type:
        return "date"
    return "string"


def _dimension_lines(
    dimension: dict[str, Any],
    column: dict[str, Any],
    *,
    primary_key: bool,
    suggestion: tuple[str, str] | None,
) -> tuple[list[str], str]:
    name = lookml_identifier(str(dimension["name"]))
    is_time = bool(dimension.get("is_time_dim"))
    block = "dimension_group" if is_time and not primary_key else "dimension"
    lines = [f"  {block}: {name} {{"]
    if primary_key:
        lines.append("    primary_key: yes")
    if is_time and not primary_key:
        lines.extend(["    type: time", "    timeframes: [raw, date, week, month, quarter, year]"])
        drill_name = f"{name}_date"
    else:
        lines.append(f"    type: {_dimension_type(column)}")
        drill_name = name
    field = safe_ident(dimension["name"])
    lines.append(f"    sql: ${{TABLE}}.{field} ;;")
    if dimension.get("display_name"):
        lines.append(f"    label: {lookml_string(str(dimension['display_name']))}")
    description = dimension.get("description") or column.get("description")
    if description:
        lines.append(f"    description: {lookml_string(str(description))}")
    if column.get("is_hidden"):
        lines.append("    hidden: yes")
    if suggestion:
        lines.append(f"    suggest_dimension: {suggestion[0]}")
        lines.append(f"    suggest_explore: {suggestion[1]}")
    lines.append("  }")
    return lines, drill_name


def emit_view(
    snapshot: dict[str, Any],
    table: dict[str, Any],
    *,
    model_slug: str,
    suggestions: dict[str, tuple[str, str]],
    warnings: list[str],
    measure_drift: dict[str, str] | None = None,
) -> EmittedView:
    view_name = lookml_identifier(str(table["alias"]))
    columns = {
        str(column["id"]): column
        for column in snapshot["columns"]
        if str(column.get("model_table_id")) == str(table["id"])
    }
    declared_keys = [column for column in columns.values() if column.get("is_primary_key")]
    if len(declared_keys) > 1:
        raise ViewEmissionError(
            f"View {view_name!r} has multiple declared primary-key columns; "
            "v1 LookML emission requires one published unique key per table"
        )
    dimensions: list[tuple[dict[str, Any], dict[str, Any]]] = []
    dimensions_by_column: dict[str, dict[str, Any]] = {}
    for dimension in snapshot["dimensions"]:
        if dimension.get("is_invalid"):
            warnings.append(f"Skipped invalid dimension {dimension.get('name')!r}.")
            continue
        source_id = dimension.get("source_column_id")
        if source_id is None:
            if dimension.get("user_defined_attribute_id"):
                warnings.append(
                    f"Skipped expression-backed dimension {dimension.get('name')!r}; "
                    "v1 emits fields backed by semantic relation columns only."
                )
            continue
        column = columns.get(str(source_id))
        if column is None:
            continue
        if explicitly_hidden_column(column):
            raise ViewEmissionError(
                f"Dimension {dimension['name']!r} in view {view_name!r} uses an explicitly hidden "
                "column. Unhide the column before exporting it to LookML."
            )
        dimensions.append((dimension, column))
        dimensions_by_column[str(column["id"])] = dimension
    for column in columns.values():
        if column.get("is_primary_key") and str(column["id"]) not in dimensions_by_column:
            raise ViewEmissionError(
                f"Declared primary key column {column.get('column_name')!r} in view "
                f"{view_name!r} must also be published as a Tessallite dimension"
            )

    field_names: set[str] = set()
    dimension_lines: list[str] = []
    drill_fields: list[str] = []
    for dimension, column in sorted(dimensions, key=lambda item: lookml_identifier(str(item[0]["name"]))):
        name = lookml_identifier(str(dimension["name"]))
        if name in field_names:
            raise ViewEmissionError(f"Duplicate LookML field {name!r} in view {view_name!r}")
        primary_key = bool(column.get("is_primary_key"))
        lines, drill_name = _dimension_lines(
            dimension,
            column,
            primary_key=primary_key,
            suggestion=suggestions.get(name),
        )
        dimension_lines.extend(lines)
        dimension_lines.append("")
        field_names.add(name)
        drill_fields.append(drill_name)

    drill_sets = {
        str(item.get("measure_id")): item
        for item in snapshot.get("drill_through_sets") or []
    }
    measure_lines: list[str] = []
    for measure in sorted(snapshot["measures"], key=lambda item: lookml_identifier(str(item["name"]))):
        # Drift marks a field invalid when its column left the source, so the
        # column may be absent from every view: report it before the lookup.
        reason = (measure_drift or {}).get(str(measure.get("id")))
        if reason or measure.get("is_invalid"):
            reason = reason or measure.get("invalid_reason")
            detail = f" {reason}" if reason else ""
            warnings.append(f"Skipped invalid measure {measure.get('name')!r}.{detail}")
            continue
        source_id = measure.get("source_column_id")
        column = columns.get(str(source_id)) if source_id else None
        # Only a plain measure that reads a source column and is not a time
        # variant translates to a LookML aggregate over that column.
        translatable = is_plain_physical_standard(measure)
        if not translatable or column is None:
            if measure.get("source_column_id") is None or not translatable:
                warnings.append(
                    f"Skipped non-physical measure {measure.get('name')!r}; "
                    "v1 does not translate calculated or variant SQL."
                )
            continue
        try:
            aggregation = measure_type(str(measure.get("default_agg") or "sum"))
        except UnsupportedMeasureError as exc:
            warnings.append(f"Skipped measure {measure.get('name')!r}; {exc}.")
            continue
        if explicitly_hidden_column(column):
            raise ViewEmissionError(
                f"Measure {measure['name']!r} in view {view_name!r} uses an explicitly hidden "
                "column. Unhide the column before exporting it to LookML."
            )
        if measure.get("semi_additive_behavior"):
            warnings.append(
                f"Skipped semi-additive measure {measure.get('name')!r}; "
                "LookML export cannot preserve its period aggregation."
            )
            continue
        if aggregation == "count" and not is_fact_table(table):
            # Explores start at fact tables, so this view is only ever joined
            # and its rows repeat once per matching fact row. The governed
            # query path cannot run a repeat-safe count of non-empty values.
            warnings.append(
                f"Skipped count measure {measure['name']!r}; LookML export counts "
                "non-empty values only on a fact table's view."
            )
            continue
        operand = measure["name"]
        if aggregation in ("count", "count_distinct"):
            dimension = dimensions_by_column.get(str(source_id))
            if dimension is None:
                warnings.append(
                    f"Skipped measure {measure['name']!r}. Counting requires a published "
                    "dimension on the counted column."
                )
                continue
            operand = dimension["name"]
        name = lookml_identifier(str(measure["name"]))
        if name in field_names:
            raise ViewEmissionError(f"Duplicate LookML field {name!r} in view {view_name!r}")
        drill_config = drill_sets.get(str(measure.get("id")))
        selected_drills: list[str] | None = None
        if drill_config:
            detail_ids = drill_config.get("detail_columns")
            if detail_ids is None:
                selected_drills = drill_fields
            else:
                selected_drills = [
                    lookml_identifier(str(dimensions_by_column[str(detail_id)]["name"]))
                    for detail_id in detail_ids
                    if str(detail_id) in dimensions_by_column
                ]
        measure_lines.extend(
            emit_measure(measure, aggregation, operand, drill_fields=selected_drills)
        )
        measure_lines.append("")
        field_names.add(name)

    lines = [
        f"view: {view_name} {{",
        f"  label: {lookml_string(str(table.get('display_name') or table['alias']))}",
    ]
    if table.get("description"):
        lines.append(f"  description: {lookml_string(str(table['description']))}")
    lines.extend(
        [
            f"  sql_table_name: {semantic_relation(model_slug, str(table['alias']))} ;;",
            "",
        ]
    )
    lines.extend(dimension_lines)
    lines.extend(measure_lines)
    if lines[-1] == "":
        lines.pop()
    lines.extend(["}", ""])
    return EmittedView(name=view_name, content="\n".join(lines), field_names=frozenset(field_names))
