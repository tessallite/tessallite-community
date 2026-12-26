"""Compute a structured diff between two model snapshots.

Each category produces {"added": [...], "removed": [...], "changed": [...]}.
Items use their stable id or the persona and tag pair. Each carries
``display_label``, the name a person recognises it by.

Singleton/dict snapshot keys (model, model_alias_map, refresh_sla_config,
ai_scheduler_config, model_settings) are compared field-by-field and returned
under ``SINGLETON_CATEGORIES`` in the diff output (Bug-5916).
"""
from __future__ import annotations

from collections.abc import Mapping
from functools import cache
from typing import Any

from shared.model_snapshot.import_contracts import SnapshotSchemaError, named_set_revert_certification
from shared.model_snapshot.serialiser import without_sampled_source_values

# Bug-5868: every list-type category from the snapshot serialiser must be
# present here so the diff endpoint returns additions/removals/changes for
# them. The previous 8-entry list silently ignored ~20 categories.
# Source statistics travel in a snapshot but are measured, not authored, so a
# statistics refresh never makes a model look edited.
DIFF_CATEGORIES = [
    # Core model structure
    "tables",
    "columns",
    "joins",
    "fact_groups",
    "conformed_dimensions",
    # Semantic layer
    "dimensions",
    "measures",
    "hierarchies",
    "named_sets",
    "named_queries",
    "semantic_programs",
    "kpis",
    "drill_through_sets",
    # Data connectivity
    "data_sources",
    "data_targets",
    "calendar_tables",
    "lineage_mappings",
    # Acceleration. Aggregates are not part of a model version, so a
    # comparison never lists them (older stored versions still hold them).
    "pockets",
    # Governance / security
    "personas",
    "data_tags",
    "persona_tag_restrictions",
    "row_security_rules",
    # Glossary
    "glossary_entries",
    # User-defined attributes
    "user_defined_attributes",
    "uda_column_refs",
    # v3 additions
    "model_parameters",
    "data_quality_rules",
    "entity_translations",
    # Model versions (present when include_versions=True)
    "model_versions",
]

_ID_FIELD = "id"

# Fields that name an item for people, most readable first. The comparison
# screen shows ``display_label`` and never decides anything from it.
_LABEL_FIELDS: dict[str, tuple[str, ...]] = {
    "model": ("display_name", "slug"),
    "dimensions": ("display_name", "name"),
    "measures": ("display_name", "name"),
    "fact_groups": ("name", "slug"),
    "conformed_dimensions": ("display_name", "name"),
    "hierarchies": ("name",),
    "pockets": ("physical_table_name",),
    "personas": ("name", "slug"),
    "named_sets": ("display_name", "name"),
    "named_queries": ("display_name", "name"),
    "semantic_programs": ("name",),
    "kpis": ("display_name", "name"),
    "data_sources": ("display_name",),
    "data_targets": ("display_name",),
    "calendar_tables": ("table_name",),
    "lineage_mappings": ("semantic_field_name",),
    "data_tags": ("tag_name",),
    "row_security_rules": ("name",),
    "glossary_entries": ("term",),
    "user_defined_attributes": ("name",),
    "model_parameters": ("display_name", "name"),
    "data_quality_rules": ("name",),
}


def _rows(snapshot: dict[str, Any], category: str) -> list[dict]:
    rows = snapshot.get(category) or []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _own_label(category: str, item: dict[str, Any]) -> str | None:
    for field in _LABEL_FIELDS.get(category, ()):
        value = item.get(field)
        if value not in (None, ""):
            return str(value)
    return None


class _Labeller:
    """Name the items of one snapshot, resolving rows that only reference others."""

    def __init__(self, snapshot: dict[str, Any]) -> None:
        # Tables, columns and joins are named the way deploy refusals name them.
        from shared.semantic.join_population_validator import (
            snapshot_column_labels,
            snapshot_join_labels,
            snapshot_table_labels,
        )

        self._names: dict[str, Mapping[str, str | None]] = {
            category: {str(row.get(_ID_FIELD)): _own_label(category, row) for row in _rows(snapshot, category)}
            for category in ("measures", "dimensions", "glossary_entries", "user_defined_attributes", "personas", "data_tags")
        }
        model = snapshot.get("model")
        if isinstance(model, dict) and model.get("id"):
            self._names["model"] = {str(model["id"]): _own_label("model", model)}
        self._names["tables"] = snapshot_table_labels(snapshot)
        self._columns = snapshot_column_labels(snapshot)
        self._joins = {
            join_id: label.get("join_label") or None
            for join_id, label in snapshot_join_labels(snapshot).items()
        }

    def _name(self, category: str, ref: Any) -> str | None:
        return self._names.get(category, {}).get(str(ref)) if ref is not None else None

    def __call__(self, category: str, item: dict[str, Any]) -> str:
        item_id = item.get(_ID_FIELD)
        if category == "tables":
            label = self._name("tables", item_id)
        elif category == "columns":
            label = self._columns.get(str(item_id))
        elif category == "joins":
            label = self._joins.get(str(item_id))
        elif category == "drill_through_sets":
            label = self._name("measures", item.get("measure_id"))
        elif category == "uda_column_refs":
            parts = (self._name("user_defined_attributes", item.get("attribute_id")),
                     self._columns.get(str(item.get("column_id"))))
            label = " -> ".join(part for part in parts if part) or None
        elif category == "persona_tag_restrictions":
            persona = self._name("personas", item["persona_id"]) or item["persona_id"]
            tag = self._name("data_tags", item["data_tag_id"]) or item["data_tag_id"]
            label = f"{persona} / {tag}"
        elif category == "entity_translations":
            target_category = {
                "measure": "measures", "dimension": "dimensions",
                "glossary_entry": "glossary_entries", "model": "model",
            }.get(item.get("entity_type"), "")
            ref = item.get("entity_id")
            target = self._name(target_category, ref) or ref or item_id
            parts = (target, item.get("field_name"))
            label = " ".join(str(part) for part in parts if part) or None
            if label and item.get("locale"):
                label = f"{label} ({item['locale']})"
        elif category == "model_versions":
            number = item.get("version_number")
            label = f"v{number}" if number is not None else None
        else:
            label = _own_label(category, item)
        return label or str(item_id if item_id is not None else "?")


#: What a build or refresh records on a summary or pocket; no modeller sets it.
BUILD_STATE_FIELDS = frozenset({
    "physical_table_name", "target_schema",
    "status", "is_stale", "invalid_reason", "failure_reason", "storage_bytes",
    "estimated_hit_rate", "hit_count", "proven_as_of_watermark",
    "physical_table_purged_at", "predictive_validated_at", "row_count",
    "row_manifest", "population_eligibility", "population_eligibility_reason",
    "population_proof_fingerprint",
})

# Fields the product records on a row by itself; they are not edits.
_RECORDED_FIELDS = {
    "tables": frozenset({"row_count_estimate", "last_stats_at"}),
    "columns": frozenset({"cardinality_estimate", "last_stats_at"}),
    "pockets": BUILD_STATE_FIELDS,
}


@cache
def _field_defaults(category: str) -> dict[str, Any]:
    """The value restore gives each field that an older version does not hold."""
    from shared.model_snapshot.preflight import ROW_FAMILIES

    model = dict(ROW_FAMILIES).get(category)
    defaults: dict[str, Any] = {}
    for column in model.__table__.columns if model is not None else ():
        if column.default is not None and column.default.is_scalar:
            defaults[column.key] = column.default.arg
        elif column.server_default is not None and isinstance(getattr(column.server_default, "arg", None), str):
            defaults[column.key] = column.server_default.arg
    return defaults


def _comparison_rows(snapshot: dict[str, Any], category: str) -> list[dict]:
    rows = snapshot.get(category) or []
    if category == "named_queries":
        # Refreshing a result alone must not make a saved definition look edited.
        return [{key: value for key, value in row.items() if key != "artifact"} for row in rows]
    if category == "persona_tag_restrictions":
        # The relation has two UUID keys and no id. Supply a stable string id
        # for the same wire contract as other categories, without editing history.
        restrictions = []
        for row in rows:
            if not row.get("persona_id") or not row.get("data_tag_id"):
                raise SnapshotSchemaError("A tag restriction needs both a persona and a data tag.")
            restrictions.append({**row, "id": f"{row['persona_id']}:{row['data_tag_id']}"})
        return restrictions
    return rows


_UNORDERED_NESTED_ROWS = {
    "aggregates": {"columns", "quantile_coverage"},
    "glossary_entries": {"synonyms", "attachments"},
}


def _in_identity_order(rows: Any) -> Any:
    if isinstance(rows, list) and all(isinstance(row, dict) and row.get("id") for row in rows):
        return sorted(rows, key=lambda row: str(row["id"]))
    return rows


def _hierarchy_levels_for_comparison(levels: Any) -> Any:
    """Older snapshots did not order level attributes by their identity."""
    if not isinstance(levels, list) or not all(isinstance(level, dict) for level in levels):
        return levels
    return [
        {**level, "attributes": _in_identity_order(level["attributes"])}
        if "attributes" in level else level
        for level in levels
    ]


def _diff_category(
    old_items: list[dict], new_items: list[dict], category: str,
    old_label: _Labeller, new_label: _Labeller,
) -> dict[str, list]:
    old_map = {item[_ID_FIELD]: item for item in old_items if _ID_FIELD in item}
    new_map = {item[_ID_FIELD]: item for item in new_items if _ID_FIELD in item}

    added = [
        {**v, "display_label": new_label(category, v)}
        for k, v in new_map.items() if k not in old_map
    ]
    removed = [
        {**v, "display_label": old_label(category, v)}
        for k, v in old_map.items() if k not in new_map
    ]
    changed = []
    defaults = _field_defaults(category)
    recorded = _RECORDED_FIELDS.get(category, frozenset())
    for k in old_map:
        if k not in new_map:
            continue
        old, new = old_map[k], new_map[k]
        field_changes: dict[str, Any] = {}
        for fk in set(old.keys()) | set(new.keys()):
            if fk == _ID_FIELD or fk in recorded:
                continue
            if fk == "owner_model_id" and not (fk in old and fk in new):
                continue  # an upgrade assigned the owner; older versions name none
            # A field added by a later release is absent from older versions.
            ov, nv = old.get(fk, defaults.get(fk)), new.get(fk, defaults.get(fk))
            if category == "hierarchies" and fk == "levels":
                ov = _hierarchy_levels_for_comparison(ov)
                nv = _hierarchy_levels_for_comparison(nv)
            elif fk in _UNORDERED_NESTED_ROWS.get(category, ()):
                ov, nv = _in_identity_order(ov), _in_identity_order(nv)
            if ov != nv:
                field_changes[fk] = {"from": ov, "to": nv}
        if field_changes:
            changed.append({
                "id": k,
                "display_label": new_label(category, new),
                "changes": field_changes,
            })

    return {"added": added, "removed": removed, "changed": changed}


# Bug-5916: singleton/dict snapshot keys that are not list-of-rows.
# These are compared field-by-field and any changes are surfaced so the
# version diff viewer shows model settings, alias maps, SLA config, etc.
SINGLETON_CATEGORIES = [
    "model",
    "model_alias_map",
    "refresh_sla_config",
    "ai_scheduler_config",
    "model_settings",
]

# Fields excluded from singleton diff because they are metadata noise,
# not meaningful model content changes.
_SINGLETON_EXCLUDE = {
    "schema_version",
    "exported_at",
}

#: Excluded from the ``model`` category ONLY (R7 review round 5, O1). These are
#: monotonic counters / draft control metadata that no longer travel in the
#: snapshot, so diffing a pre-exclusion version against a post-exclusion one
#: would otherwise show a phantom "model.data_epoch: 7 -> None" that is not a
#: model change. Scoped to ``model`` because ``model_settings`` is an arbitrary
#: user-keyed dict — a setting literally named ``data_epoch`` must still diff.
_MODEL_ONLY_EXCLUDE = {
    "deploy_epoch", "security_epoch", "data_epoch", "data_refreshed_at", "dependency_revision",
}


def _diff_singleton(
    old_val: dict | None,
    new_val: dict | None,
    extra_exclude: set[str] | None = None,
) -> dict[str, Any]:
    """Produce a field-level diff for a singleton/dict snapshot key.

    Returns ``{"changes": {field: {"from": ..., "to": ...}}}`` when
    differences exist, or an empty dict when both sides are identical.
    """
    old_val = old_val or {}
    new_val = new_val or {}
    changes: dict[str, Any] = {}
    for fk in set(old_val.keys()) | set(new_val.keys()):
        if fk in _SINGLETON_EXCLUDE or (extra_exclude and fk in extra_exclude):
            continue
        ov, nv = old_val.get(fk), new_val.get(fk)
        if ov != nv:
            changes[fk] = {"from": ov, "to": nv}
    if not changes:
        return {}
    return {"changes": changes}


def _named_sets_for_comparison(snapshot: dict[str, Any]) -> list[dict]:
    rows = snapshot.get("named_sets") or []
    certification = named_set_revert_certification(snapshot)
    if certification is None:
        return rows
    return [
        {**row, "certification_status": certification[row["id"]]} if "id" in row else row
        for row in rows
    ]


def diff_snapshots(
    old_snapshot: dict[str, Any],
    new_snapshot: dict[str, Any],
    *,
    use_named_set_certification_baseline: bool = True,
) -> dict[str, dict[str, list]]:
    """Return per-category diff between two model snapshots."""
    old_snapshot = without_sampled_source_values(old_snapshot)
    new_snapshot = without_sampled_source_values(new_snapshot)
    result: dict[str, dict[str, Any]] = {}
    old_label, new_label = _Labeller(old_snapshot), _Labeller(new_snapshot)
    for cat in DIFF_CATEGORIES:
        if cat == "named_sets" and use_named_set_certification_baseline:
            old_items = _named_sets_for_comparison(old_snapshot)
            new_items = _named_sets_for_comparison(new_snapshot)
        else:
            old_items = _comparison_rows(old_snapshot, cat)
            new_items = _comparison_rows(new_snapshot, cat)
        result[cat] = _diff_category(old_items, new_items, cat, old_label, new_label)

    # Bug-5916: diff singleton/dict snapshot keys so version comparison
    # surfaces model scalar, alias map, SLA, scheduler, and settings changes.
    for cat in SINGLETON_CATEGORIES:
        old_val = old_snapshot.get(cat)
        new_val = new_snapshot.get(cat)
        diff = _diff_singleton(
            old_val, new_val,
            extra_exclude=_MODEL_ONLY_EXCLUDE if cat == "model" else None,
        )
        if diff:
            result[cat] = diff
    return result
