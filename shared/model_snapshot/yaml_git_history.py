"""Definition details carried in model YAML for Git review."""
from __future__ import annotations

from typing import Any

from shared.model_snapshot.governance_fields import KPI_GOVERNANCE_FIELDS


def _reference(names: dict[str, Any], value: Any) -> Any:
    if value is None:
        return None
    # Historical definitions may refer to an object no longer in the model.
    # Preserve the saved reference so a change between two such IDs is visible.
    return names.get(str(value), {"unresolved_id": str(value)})


def _names(snapshot: dict, section: str, field: str = "name") -> dict[str, str]:
    return {
        str(row["id"]): row[field] for row in snapshot.get(section) or []
        if row.get("id") and row.get(field)
    }


def _definition(row: dict, excluded: set[str], references: dict[str, tuple[str, dict]]) -> dict:
    definition = {}
    for field, value in sorted(row.items()):
        if field in excluded:
            continue
        if field in references:
            label, names = references[field]
            definition[label] = _reference(names, value)
        else:
            definition[field] = value
    return definition


def build_git_history(
    snapshot: dict,
    table_names: dict[str, str],
    column_names: dict[str, tuple[str, str]],
    omitted_grants: dict,
) -> dict:
    """Project the saved definitions while leaving runtime and source data out."""
    history: dict[str, Any] = {}
    if "require_persona" in snapshot:
        history["require_persona"] = snapshot["require_persona"]
    if omitted_grants:
        history["persona_grants_on_omitted_fields"] = omitted_grants

    columns = {
        str(key): {"table": table, "column": column}
        for key, (table, column) in column_names.items() if table and column
    }
    hidden = [row for row in snapshot.get("columns") or [] if row.get("is_hidden")]
    if hidden:
        history["hidden_columns"] = [
            _reference(columns, row["id"])
            for row in sorted(hidden, key=lambda row: (column_names.get(row["id"], ("", "")), str(row["id"])))
        ]
    omitted = {"id", "model_id", "created_at", "updated_at"}
    row_rules = snapshot.get("row_security_rules") or []
    if row_rules:
        history["row_security_rules"] = [
            _definition(row, omitted, {"mapping_table_id": ("mapping_table", table_names)})
            for row in sorted(row_rules, key=lambda row: row["name"])
        ]
    tags = sorted(snapshot.get("data_tags") or [], key=lambda row: row["tag_name"])
    if tags:
        history["data_tags"] = [
            {
                "name": row["tag_name"],
                "description": row.get("description"),
                "columns": sorted(
                    (_reference(columns, col_id) for col_id in row.get("column_ids") or []),
                    key=str,
                ),
            }
            for row in tags
        ]
    restrictions = snapshot.get("persona_tag_restrictions") or []
    if restrictions:
        persona_names = _names(snapshot, "personas", "slug")
        tag_names = _names(snapshot, "data_tags", "tag_name")
        history["persona_tag_restrictions"] = sorted(
            (
                {
                    "persona": _reference(persona_names, row["persona_id"]),
                    "tag": _reference(tag_names, row["data_tag_id"]),
                }
                for row in restrictions
            ),
            key=lambda row: (str(row["persona"]), str(row["tag"])),
        )
    kpis = snapshot.get("kpis") or []
    if kpis:
        measure_names = _names(snapshot, "measures")
        kpi_names = _names(snapshot, "kpis")
        kpi_refs = {
            "value_measure_id": ("value_measure", measure_names),
            "goal_measure_id": ("goal_measure", measure_names),
            "target_measure_id": ("target_measure", measure_names),
            "time_dimension_id": ("time_dimension", _names(snapshot, "dimensions")),
            "parent_kpi_id": ("parent_kpi", kpi_names),
        }
        definition_excluded = omitted | set(KPI_GOVERNANCE_FIELDS) | {"created_by"}
        history["kpis"] = [
            _definition(row, definition_excluded, kpi_refs)
            for row in sorted(kpis, key=lambda row: row["name"])
        ]
    return history
