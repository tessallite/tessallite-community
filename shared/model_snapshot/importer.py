"""Cross-tenant snapshot rewriter (Phase 6).

Takes an export bundle produced by ``snapshot_model`` (or wrapped via
the export endpoint) and produces a *new* snapshot with:

  - every primary key replaced by a fresh UUID
  - every foreign-key reference rewritten to track the new PKs
  - ``project_connection_id`` on data_sources / data_targets remapped
    via the caller-supplied mapping (per F-11: connections never travel
    cross-tenant; the importer must rebind to local connections)
  - every column's comparison rule recorded as unknown: the exported rule
    describes the database it was discovered on

The rewritten snapshot is then handed to ``rehydrate_into_live`` against
a freshly-created Model row. No existing model state is touched.
"""
from __future__ import annotations

import uuid
from copy import deepcopy
from typing import Any
from uuid import UUID

from shared.model_snapshot.import_contracts import REVERT_CERTIFICATION_KEY, SUSPENDED_TIME_DIMENSIONS
from shared.semantic.model_table_alias import normalize_legacy_alias_column_ids
from shared.semantic.join_keyword import (
    is_orientation_declared,
    split_join_token,
)
from shared.semantic.join_orientation_backfill import (
    backfill_orientation,
    resolves_no_fan_out,
)
from shared.recipes.schema import SemanticProgramSchemaError, validate_semantic_program
from shared.security.persona_filter_keys import normalise_snapshot_persona_filter_keys


_ID_KEYED_LAYOUT_MAPS = frozenset({
    ("model", "canvas_layout", "tables"),
    ("model", "canvas_layout", "edges"),
})


def _fresh() -> str:
    return str(uuid.uuid4())


def _collect_pks(
    snapshot: dict[str, Any], mapping: dict[str, str] | None = None
) -> dict[str, str]:
    """Re-key declared snapshot row identities using their ORM UUID fields.

    ``mapping`` is shared by a model's live shape and historical versions so
    the same source identity gets one imported identity across every version.
    """
    from shared.db import models
    from shared.deploy_resolver_core import SnapshotValueError, coerce_snapshot_field
    from shared.model_snapshot.preflight import validate_snapshot_structure

    rows = validate_snapshot_structure(snapshot)
    if mapping is None:
        mapping = {}

    # Project bundles include cross-model recipes outside the model snapshot
    # row families. Their identity follows the same declared UUID contract.
    for index, row in enumerate(snapshot.get("semantic_programs") or []):
        if not isinstance(row, dict):
            raise SnapshotValueError(f"semantic_programs[{index}]: expected an object")
        rows.append((f"semantic_programs[{index}]", models.ProjectCrossModelRecipe, row))

    for path, owner, row in rows:
        if "id" not in owner.__table__.columns or "id" not in row:
            continue
        old = row["id"]
        typed = coerce_snapshot_field(old, owner, "id")
        if typed is None:
            raise SnapshotValueError(f"{path}.id: snapshot identity cannot be null")
        if old not in mapping:
            mapping[old] = _fresh()
    return mapping


def _rewrite_node(
    node: Any, pk_map: dict[str, str], *,
    path: tuple[str, ...] = (),
) -> Any:
    """Relocate declared identity fields, preserving text and literal values."""
    from sqlalchemy import Uuid
    from shared.db import models
    from shared.model_snapshot.preflight import (
        ROW_FAMILIES, _SINGLE_ROW_FAMILIES, _NESTED_LIST_FAMILIES,
        _NESTED_OBJECT_FAMILIES,
    )
    from shared.recipes.schema import collect_combine_references

    # ORM identities apply only to serializer row locations. JSON content under
    # those rows (filters, parameters, rule configs, captions) stays authored data.
    row_types = {(family,): owner for family, owner in (*ROW_FAMILIES, *_SINGLE_ROW_FAMILIES)}
    row_types[("model",)] = models.Model
    row_types[("semantic_programs",)] = models.ProjectCrossModelRecipe
    for nested in (_NESTED_LIST_FAMILIES, _NESTED_OBJECT_FAMILIES):
        for family, children in nested.items():
            row_types.update({(family, key): owner for key, owner in children})
    row_types[("hierarchies", "levels", "attributes")] = models.HierarchyLevelAttribute
    row_types[("aggregates", "quantile_coverage")] = models.QuantileCoverage
    typed_fields = {
        (*location, column.name)
        for location, owner in row_types.items()
        for column in owner.__table__.columns
        if isinstance(column.type, Uuid) and column.name not in {"created_by", "owner_user_id"}
    }
    typed_fields.update({
        ("model", "default_drill_dimension_ids"),
        ("semantic_programs", "home_measure_id"),
        ("model_settings", "pocket.target_id"),
        ("data_tags", "column_ids"),
        ("dimensions", "calc_expression_tables"),
        ("personas", "included_measure_ids"), ("personas", "included_dimension_ids"),
        ("personas", "included_hierarchy_ids"), ("personas", "restricted_column_ids"),
        ("personas", "cls_blocked_measure_ids"), ("personas", "cls_blocked_dimension_ids"),
        ("drill_through_sets", "joined_dimension_ids"),
        ("drill_through_sets", "detail_columns"),
        ("drill_through_sets", "source_join_path"),
        ("joins", "key_pairs", "left", "id"),
        ("joins", "key_pairs", "right", "id"),
        ("hierarchies", "levels", "key_attribute_id"),
        ("hierarchies", "levels", "attributes", "attribute_id"),
        ("hierarchies", "date_config", "source_attribute_id"),
        ("hierarchies", "date_config", "calendar_table_id"),
        ("hierarchies", "date_config", "generated_dimension_ids"),
        ("hierarchies", "date_config", "generated_year_caption_attribute_ids"),
        ("hierarchies", "date_config", "generated_level_keys", "id"),
        ("hierarchies", "date_config", "generated_level_keys", "key_attribute_id"),
        ("aggregates", "grain_keys", "source_dimension_id"),
        ("aggregates", "grain_keys", "input_column_ids"),
        ("kpis", "business_definition", "formula", "components", "measure_id"),
        ("kpis", "business_definition", "filters", "dimension_id"),
        ("kpis", "business_definition", "time_window", "dimension_id"),
        ("kpis", "business_definition", "target", "measure_id"),
    })
    # Builder references are metadata; filter values/defaults and KPI names are
    # authored content even when their text equals a relocated UUID.
    typed_fields.update(
        ("kpis", "business_definition", "formula", key)
        for key in (
            "measure_id", "numerator_measure_id", "denominator_measure_id",
            "measure_a_id", "measure_b_id", "dimension_id", "by_dimension_id",
        )
    )

    def relocate(value):
        return pk_map.get(value, value) if isinstance(value, str) else value

    def program(value):
        result = deepcopy(value)
        for operand in result.get("operands", []):
            for key in ("id", "model_id", "fact_group_id"):
                if key in operand:
                    operand[key] = relocate(operand[key])
            if "measure_ids" in operand:
                operand["measure_ids"] = [relocate(item) for item in operand["measure_ids"]]
            for binding in operand.get("dimension_bindings", []):
                for key in ("conformed_dimension_id", "binding_id"):
                    if key in binding:
                        binding[key] = relocate(binding[key])
        output = result.get("output") or {}
        for alignment in output.get("alignment", []):
            alignment["conformed_dimension_id"] = relocate(alignment["conformed_dimension_id"])
        for column in output.get("columns", []):
            source = column.get("source")
            if isinstance(source, dict):
                for key in ("operand_id", "measure_id"):
                    if key in source:
                        source[key] = relocate(source[key])
        if "combine" in result:
            for reference in collect_combine_references(result["combine"]):
                for key in ("operand_id", "measure_id"):
                    if key in reference.container:
                        reference.container[key] = relocate(reference.container[key])
        return result

    def rewrite(value, node_path):
        if isinstance(value, dict):
            if node_path == ("semantic_programs", "semantic_program"):
                return program(value)
            if node_path == ("personas", "default_filters"):
                return {relocate(key): deepcopy(item) for key, item in value.items()}
            if node_path == (REVERT_CERTIFICATION_KEY,):
                return {relocate(set_id): status for set_id, status in value.items()}
            if node_path == ("data_sources", "config", SUSPENDED_TIME_DIMENSIONS):
                return {relocate(dimension): relocate(column) for dimension, column in value.items()}
            if node_path in _ID_KEYED_LAYOUT_MAPS:
                # The diagram keeps each card's position under its table id and
                # each relationship's route under its join id.
                return {relocate(key): part for key, part in value.items()}
            return {key: rewrite(part, (*node_path, key)) for key, part in value.items()}
        if isinstance(value, list):
            return [rewrite(part, node_path) for part in value]
        return relocate(value) if node_path in typed_fields else value

    return rewrite(node, path)


def remap_connections(
    snapshot: dict[str, Any], connection_mapping: dict[str, str]
) -> tuple[dict[str, Any], list[str]]:
    """Replace ``project_connection_id`` on every source/target.

    Returns (snapshot, missing) where ``missing`` lists the source/target
    old connection ids and source/target labels with no mapping entry. The caller
    decides whether to fail the import or accept partial rebinding.
    """
    missing: list[str] = []
    for s in snapshot.get("data_sources", []) or []:
        old = s.get("project_connection_id")
        if isinstance(old, str) and old in connection_mapping:
            s["project_connection_id"] = connection_mapping[old]
        else:
            missing.append(f"connection_mapping key={old!r} (source: {s.get('display_name') or s.get('id')})")
    for t in snapshot.get("data_targets", []) or []:
        old = t.get("project_connection_id")
        if isinstance(old, str) and old in connection_mapping:
            t["project_connection_id"] = connection_mapping[old]
        else:
            missing.append(f"connection_mapping key={old!r} (target: {t.get('display_name') or t.get('id')})")
    return snapshot, missing




def normalise_snapshot_join_orientations(
    snapshot: dict[str, Any],
    *,
    strict: bool = False,
) -> dict[str, Any]:
    """Return a copy of ``snapshot`` with legacy join orientations normalised.

    Applies migration 0194/0269's ``backfill_orientation`` policy without
    mutating ``snapshot`` or its nested join dicts, so a stored historical
    ``ModelVersion.snapshot_json`` remains unchanged when a copy is normalised
    at the revert/restore boundary (Bug-11472).

    When ``strict=True``, malformed ``joins`` sections or join tokens whose
    orientation cannot be resolved raise ``SnapshotSchemaError``.
    """
    def _fail(msg: str) -> None:
        from shared.model_snapshot.rehydrator import SnapshotSchemaError

        raise SnapshotSchemaError(msg)

    if not isinstance(snapshot, dict):
        if strict:
            _fail(f"Expected dict snapshot, got {type(snapshot).__name__}")
        return snapshot
    joins = snapshot.get("joins")
    if joins is None:
        return dict(snapshot)
    if not isinstance(joins, list):
        if strict:
            _fail("Snapshot 'joins' section must be a list")
        return dict(snapshot)

    normalised_joins: list[Any] = []
    changed = False
    for idx, join in enumerate(joins):
        if not isinstance(join, dict):
            if strict:
                _fail(f"Snapshot joins[{idx}] must be an object")
            normalised_joins.append(join)
            continue
        raw_join_type = join.get("join_type")
        raw_cardinality = join.get("cardinality")
        if not all(
            v is None or isinstance(v, str)
            for v in (raw_join_type, raw_cardinality)
        ):
            if strict:
                _fail(
                    f"Join {join.get('id') or idx} carries a non-string "
                    f"join_type/cardinality ({raw_join_type!r}/{raw_cardinality!r}) "
                    "that cannot be resolved"
                )
            normalised_joins.append(join)
            continue
        if is_orientation_declared(raw_join_type):
            normalised_joins.append(dict(join))
            continue
        orientation = backfill_orientation(raw_join_type)
        if orientation is None or not is_orientation_declared(orientation):
            if strict:
                _fail(
                    f"Join {join.get('id') or idx} join_type {raw_join_type!r} "
                    "orientation could not be resolved"
                )
            normalised_joins.append(dict(join))
            continue
        new_join = dict(join)
        new_join["join_type"] = orientation
        _orientation, legacy_cardinality = split_join_token(raw_join_type)
        if resolves_no_fan_out(raw_cardinality):
            if legacy_cardinality is not None:
                new_join["cardinality"] = legacy_cardinality
            elif "cardinality" in new_join:
                new_join["cardinality"] = None
        normalised_joins.append(new_join)
        changed = True

    out = dict(snapshot)
    if changed or strict:
        out["joins"] = normalised_joins
    return out


def _normalise_imported_join_orientations(snapshot: dict[str, Any]) -> None:
    """Apply migration 0194's join policy to a snapshot entering by import."""
    normalised = normalise_snapshot_join_orientations(snapshot, strict=False)
    if "joins" in normalised:
        snapshot["joins"] = normalised["joins"]


def prepare_snapshot_for_import(
    snapshot: dict[str, Any],
    *,
    new_model_id: UUID,
    connection_mapping: dict[str, str] | None = None,
    shared_pk_map: dict[str, str] | None = None,
    allow_cross_model_semantic: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """Rewrite a snapshot for cross-tenant import.

    The returned snapshot is safe to feed into ``rehydrate_into_live``
    against a freshly-created Model row whose id is ``new_model_id``.

    ``shared_pk_map``: when supplied, the PK re-key uses/EXTENDS this map instead
    of building a fresh one, so a model's live shape and each of its version
    snapshots re-key identically (Bug-7623 R2 — id continuity a revert needs to
    re-attach preserved governance and match preserved aggregates by id). The
    caller passes the SAME dict for the live shape and every version of that
    model. The model PK is forced to ``new_model_id`` in every case.

    ``allow_cross_model_semantic`` is reserved for the project importer, which
    preflights every participating model and supplies one project-wide UUID
    map. Standalone model/catalog imports have no safe destination map for a
    remote operand and therefore refuse such declarations instead of retaining
    source-project UUIDs.

    Returns (snapshot, missing_connections).
    """
    from shared.connector_qualify import check_registrable_name
    from shared.model_snapshot.import_contracts import SnapshotSchemaError, normalize_retired_kpi_trend
    from shared.model_snapshot.preflight import snapshot_period_date_references, validate_snapshot_structure

    rows = validate_snapshot_structure(snapshot)
    problems: list[str] = []
    # Rekeying can replace a malformed reference when the target ID uses the same spelling.
    snapshot_period_date_references(rows, problems)
    for _path, owner, row in rows:
        if owner.__tablename__ == "model_tables" and row.get("physical_name"):
            try:
                check_registrable_name(row["physical_name"])
            except ValueError as exc:
                problems.append(str(exc))
    if problems:
        raise SnapshotSchemaError("Import refused: " + "; ".join(problems))
    snapshot = normalize_legacy_alias_column_ids(snapshot)
    snapshot = normalize_retired_kpi_trend(snapshot)
    snapshot = normalise_snapshot_persona_filter_keys(snapshot)

    if not allow_cross_model_semantic:
        source_model_id = str((snapshot.get("model") or {}).get("id") or "")
        for index, declaration in enumerate(snapshot.get("semantic_programs") or []):
            if not isinstance(declaration, dict):
                continue
            program = declaration.get("semantic_program")
            if program is None:
                continue
            try:
                validate_semantic_program(
                    program,
                    path=f"$.semantic_programs[{index}].semantic_program",
                )
            except SemanticProgramSchemaError as exc:
                raise ValueError(str(exc)) from exc
            remote_models = {
                str(operand.get("model_id"))
                for operand in program["operands"]
                if isinstance(operand, dict)
                and str(operand.get("model_id")) != source_model_id
            }
            if remote_models:
                raise ValueError(
                    "Standalone model import cannot carry a cross-model "
                    "semantic_program; use a project bundle so all operand "
                    "models are remapped together"
                )

    # Step 1: collect all old PKs and assign new ones (extending the shared map
    # when one is provided, so overlapping ids re-key consistently).
    pk_map = _collect_pks(snapshot, shared_pk_map)
    # Force the model PK to the caller-chosen new id (so the freshly
    # inserted Model row matches what we rehydrate into).
    old_model_id = (snapshot.get("model") or {}).get("id")
    if isinstance(old_model_id, str):
        pk_map[old_model_id] = str(new_model_id)

    # Step 2: relocate typed references into a fresh dict/list tree.
    # The preflight and PK collection above only read the input; copying it
    # before this rebuilding pass would traverse a large history twice.
    snapshot = _rewrite_node(snapshot, pk_map)

    # Destination-dependent references stay explicit. The installation owner
    # resolves mapped identities or refuses an unrepresentable foreign key.

    # Step 4: repair pre-0194 join declarations. This function is used only at
    # import boundaries, so normal version reverts continue to restore verbatim.
    _normalise_imported_join_orientations(snapshot)

    # Step 5: only the connected source can say how it compares text, and an
    # import does not ask it. A version restore does not pass here, so it keeps
    # the rules recorded for the same model.
    for column in snapshot.get("columns") or []:
        column["source_collation"] = "__unknown__"

    # Step 6: rebind project_connection_id values via the caller mapping.
    snapshot, missing = remap_connections(snapshot, connection_mapping or {})
    return snapshot, missing
