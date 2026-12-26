"""YAML model serialiser — human-readable export for Git version control.

Converts an internal model snapshot dict (produced by serialiser.snapshot_model)
into a clean YAML string designed to be readable by a non-technical person.

Design rules:
  - No UUIDs in output — names are the primary keys.
  - No internal metadata (created_at, is_invalid, etc.).
  - Plain English field names.
  - Sorted lists for stable diffs.

Lossiness is DECLARED, never silent (Bug-6294)
----------------------------------------------
This format deliberately carries the readable semantic core of a model, not the
whole model. That is a fine design choice; what was not fine was that the loss
was INVISIBLE. A user could export a model to YAML, edit it, re-import it, and
silently lose configuration with no error and no warning — and the format
specification told them the format was "roundtrippable", which it is not.

Three things changed here, and they are the contract this module now keeps:

1. Fields that are cheap to represent and CHANGE THE NUMBERS or the VISIBILITY
   of a model are now carried and read back: ``additive`` (an ``is_additive``
   reset to its True default turns a non-summable measure summable —
   Bug-8257's exact wrong-numbers vector), ``hidden`` on measures and
   dimensions (a hidden field silently becoming visible is an exposure, and the
   spec already documented ``hidden`` while the code never emitted it),
   ``calc_agg_mode`` on calculated measures (``expression_as_written`` vs
   ``per_row_then_aggregate`` are different numbers, and the field is REQUIRED
   by the create API), and an explicit ``time`` flag so a non-time dimension on
   a date column does not become a time dimension on the way back.

2. Everything the format still cannot represent is DECLARED per export in a
   ``not_exported`` block, listing only what THIS model actually carries. A
   simple model exports a clean file; a model with KPIs, aggregates or row
   security says so, in the file, next to the data.

3. The specification document was corrected to match this code.

Portable fields also belong in the deserialiser. Git adds a review-only
section and retains the disclosure about what YAML import would omit.
"""
from __future__ import annotations

from typing import Any, Iterator

import yaml

from shared.schemas.measure_kinds import is_time_variant
from shared.model_snapshot.yaml_deserialiser import yaml_variant_missing_base
from shared.model_snapshot.yaml_git_history import build_git_history
from shared.schemas.domains.aggregates_security import (
    DEFAULT_POPULATION_PARTICIPATION,
    POPULATION_PARTICIPATION_SOURCE_DEFAULT,
)
from shared.schemas.domains.hierarchies import COMPARISON_ROLE


class YamlExportUnsupportedError(ValueError):
    """A model property would change meaning if exported to this YAML format."""

    code = "yaml_model_unsupported"


class YamlCalculatedPeriodUnsupportedError(YamlExportUnsupportedError):
    code = "yaml_period_date_unsupported"


class YamlSourceBindingUnsupportedError(YamlExportUnsupportedError):
    code = "yaml_source_binding_unsupported"


def _table_connection_id(snapshot: dict[str, Any]) -> str | None:
    table_sources = {str(row["source_id"]) for row in snapshot.get("tables", []) if "source_id" in row}
    if not table_sources:
        return None
    sources = {
        str(row["id"]): row.get("project_connection_id")
        for row in snapshot.get("data_sources", [])
    }
    if not table_sources <= sources.keys() or any(not sources[key] for key in table_sources):
        raise YamlSourceBindingUnsupportedError("Model has an unresolved table source.")
    connection_ids = {str(sources[key]) for key in table_sources}
    if len(connection_ids) != 1:
        raise YamlSourceBindingUnsupportedError(
            "Model uses multiple connections, which model YAML cannot preserve."
        )
    return next(iter(connection_ids))


_JOIN_TYPE_MAP = {
    "many_to_one": "many-to-one",
    "one_to_many": "one-to-many",
    "one_to_one": "one-to-one",
    "many_to_many": "many-to-many",
}

# Bug-6294: snapshot sections this format cannot represent, and the plain
# sentence each one contributes to the exported ``not_exported`` disclosure.
# Only sections the model ACTUALLY populates are listed on any given export, so
# a simple model still produces a clean file.
#
# Ordered deliberately: the entries that change NUMBERS or ACCESS come first,
# because that is the order a reader needs to evaluate the risk of editing and
# re-importing the file.
_NOT_EXPORTED: tuple[tuple[str, str], ...] = (
    (
        "row_security_rules",
        "row-level security rules — re-importing this file creates a model with "
        "NO row filtering",
    ),
    (
        "persona_tag_restrictions",
        "persona column/tag restrictions",
    ),
    ("data_tags", "data classification tags"),
    ("kpis", "KPI definitions, targets and thresholds"),
    ("aggregates", "aggregate table definitions"),
    ("pockets", "pocket table definitions"),
    ("calendar_tables", "custom calendar tables (retail 4-5-4, fiscal, hijri)"),
    (
        "user_defined_attributes",
        "user-defined attributes outside the exported field and hierarchy dependencies",
    ),
    ("model_settings", "per-model settings"),
    ("model_alias_map", "the agent’s phrase-to-field map"),
    ("named_sets", "named sets"),
    (
        "named_queries",
        "named queries (saved semantic queries and their refresh policies)",
    ),
    ("glossary_entries", "business glossary entries"),
    ("data_quality_rules", "data quality rules"),
    ("drill_through_sets", "drill-through column sets"),
    ("model_parameters", "model parameters"),
    ("lineage_mappings", "external lineage mappings"),
    ("entity_translations", "entity translations"),
    ("refresh_sla_config", "refresh SLA configuration"),
    ("ai_scheduler_config", "AI scheduler configuration"),
    (
        "fact_groups",
        "explicit fact-group declarations and table bindings",
    ),
    (
        "conformed_dimensions",
        "project-scoped conformed-dimension identities and model bindings",
    ),
    (
        "semantic_programs",
        "typed shared-calculation declarations and cross-model references",
    ),
)

# Measure fields the format does not carry. Listed separately because they are
# per-measure settings rather than whole sections, and because losing one of
# them is a silent behaviour change inside a measure that otherwise looks
# faithfully round-tripped.
_MEASURE_FIELDS_NOT_EXPORTED: tuple[tuple[str, str], ...] = (
    (
        "semi_additive_account_column_id",
        "the account column of by-account semi-additive measures",
    ),
    (
        "cross_model_source_measure_id",
        "cross-model measure references",
    ),
    (
        "calendar_model_table_id",
        "the calendar binding of time-variant measures",
    ),
)

_DIM_TYPE_MAP = {
    "string": "text",
    "varchar": "text",
    "text": "text",
    "integer": "number",
    "int": "number",
    "bigint": "number",
    "float": "number",
    "double": "number",
    "numeric": "number",
    "decimal": "number",
    "date": "date",
    "timestamp": "date",
    "timestamptz": "date",
    "datetime": "date",
    "boolean": "boolean",
    "bool": "boolean",
}


def snapshot_to_yaml(
    snapshot: dict[str, Any],
    *,
    project_name: str | None = None,
    connection_name: str | None = None,
    omitted_sections: set[str] | None = None,
    connection_names: dict[str, str] | None = None,
    for_git_history: bool = False,
) -> str:
    return _render_yaml(
        snapshot, connection_name=connection_name, connection_names=connection_names,
        omitted_sections=omitted_sections, for_git_history=for_git_history, original=False,
    )


def legacy_git_artifacts(snapshot: dict[str, Any]) -> Iterator[str]:
    """Exact candidates for unqualified tags only. Never relax portable export checks.

    Validate the expanded representation first. The original writer predates
    compound joins, so it cannot establish identity for snapshots using them.
    """
    yield _render_yaml(snapshot, original=False)
    if not any(join.get("key_pairs") is not None for join in snapshot.get("joins", [])):
        yield _render_yaml(snapshot, original=True)


def _render_yaml(
    snapshot: dict[str, Any], *, original: bool,
    connection_name: str | None = None, connection_names: dict[str, str] | None = None,
    omitted_sections: set[str] | None = None, for_git_history: bool = False,
) -> str:
    connection_id = _table_connection_id(snapshot)
    if connection_names is not None and connection_id is not None:
        connection_name = connection_names.get(connection_id)
        if not connection_name:
            raise YamlSourceBindingUnsupportedError(
                "Model’s source connection has no name in this project."
            )
    model_meta = snapshot.get("model", {})

    id_to_table: dict[str, str] = {}
    id_to_column: dict[str, tuple[str, str]] = {}

    for t in snapshot.get("tables", []):
        tid = t.get("id", "")
        # Real snapshot_model() output keys the table name on `alias`
        # (the per-model handle), falling back to physical_name/display_name.
        tname = (
            t.get("alias")
            or t.get("display_name")
            or t.get("physical_name")
            or ""
        )
        id_to_table[tid] = tname

    id_to_col_type: dict[str, str] = {}
    id_to_col_primary_key: dict[str, bool] = {}
    id_to_col_hidden: dict[str, bool] = {}

    for c in snapshot.get("columns", []):
        cid = c.get("id", "")
        table_id = c.get("model_table_id", "")
        tname = id_to_table.get(table_id, "")
        cname = c.get("column_name") or ""
        id_to_column[cid] = (tname, cname)
        id_to_col_type[cid] = c.get("data_type", "")
        id_to_col_primary_key[cid] = bool(c.get("is_primary_key"))
        # Bug-6294: hidden-ness is a ModelColumn property that the API cascades
        # onto the measure/dimension it backs (see measures.py ``is_hidden``),
        # NOT a column on Measure/Dimension. Resolve it from the same place the
        # product does so the exported flag means what the UI shows.
        id_to_col_hidden[cid] = bool(c.get("is_hidden"))

    def _resolve_column(col_id: str | None) -> tuple[str, str] | None:
        if not col_id:
            return None
        return id_to_column.get(col_id)

    def _resolve_column_type(col_id: str | None) -> str:
        if not col_id:
            return ""
        return id_to_col_type.get(col_id, "")

    def _resolve_column_primary_key(col_id: str | None) -> bool:
        if not col_id:
            return False
        return id_to_col_primary_key.get(col_id, False)

    def _resolve_column_hidden(col_id: str | None) -> bool:
        if not col_id:
            return False
        return id_to_col_hidden.get(col_id, False)

    doc: dict[str, Any] = {}

    id_to_measure_name: dict[str, str] = {
        m.get("id", ""): m.get("name", "")
        for m in snapshot.get("measures", [])
    }

    doc["model"] = _build_model_section(model_meta, connection_name)
    doc["tables"] = _build_tables(snapshot, id_to_table, id_to_column)
    if original:
        for field in ("aggregations_enabled", "include_all_measures"):
            doc["model"].pop(field, None)
        if not model_meta.get("max_aggregates"):
            doc["model"].pop("max_aggregates", None)
        for table in doc["tables"]:
            for field in ("alias_of", "display_name", "columns"):
                table.pop(field, None)
    calculated_attributes, attribute_refs, unresolved_levels = _build_calculated_attributes(snapshot, original=original)
    if calculated_attributes:
        doc["calculated_attributes"] = calculated_attributes
    doc["joins"] = _build_joins(snapshot, id_to_table, id_to_column, attribute_refs)
    doc["measures"] = _build_measures(
        snapshot, _resolve_column, id_to_measure_name, _resolve_column_hidden,
        attribute_refs,
        None if original else {str(h["id"]): h["name"] for h in snapshot.get("hierarchies", []) if h.get("id")},
    )
    doc["dimensions"] = _build_dimensions(
        snapshot,
        _resolve_column,
        _resolve_column_type,
        _resolve_column_primary_key,
        _resolve_column_hidden,
        attribute_refs, original=original,
    )
    doc["hierarchies"] = _build_hierarchies(snapshot, id_to_column, attribute_refs, original=original)

    # Bug-6294: declare what this specific model carries that the format cannot
    # represent. Placed LAST in the document so it does not push the model
    # content below the fold, but always present when there is anything to say.
    model_omissions: set[str] = set()
    not_exported = _build_not_exported(
        snapshot, exported_attribute_ids=set(attribute_refs), omitted_sections=model_omissions, original=original,
    )
    if for_git_history and not_exported:
        not_exported[0] = "Importing this YAML does not restore the following configuration:"
    legacy_dimensions = sorted(
        row["name"] for row in snapshot.get("dimensions", [])
        if row.get("calc_expression") and not row.get("is_invalid")
    )
    if legacy_dimensions and not original:
        not_exported.append(
            "dimensions with retired direct expressions: " + ", ".join(legacy_dimensions)
        )
    if unresolved_levels:
        not_exported.append(
            "the calculated field behind hierarchy level(s) "
            + ", ".join(unresolved_levels)
            + ", which no longer resolves; the level is exported by name only"
        )
    # Drill-through references must name dimensions that actually travelled.
    exported_dimensions = {row["name"] for row in doc["dimensions"]}
    dimension_names = {str(row["id"]): row["name"] for row in snapshot.get("dimensions", []) if row.get("id")}
    default_drill = [
        dimension_names.get(str(dimension_id), "unknown dimension")
        for dimension_id in model_meta.get("default_drill_dimension_ids") or []
    ]
    included_drill = [name for name in default_drill if name in exported_dimensions]
    if original:
        included_drill = [
            dimension_names[str(key)] for key in model_meta.get("default_drill_dimension_ids") or []
            if dimension_names.get(str(key))
        ]
    if included_drill:
        doc["model"]["default_drill_through"] = included_drill
    omitted_drill = [name for name in default_drill if name not in exported_dimensions]
    if omitted_drill and not original:
        not_exported.append("default drill-through columns omitted: " + ", ".join(omitted_drill))
    omitted_grants: dict = {}
    doc["personas"] = _build_personas(
        snapshot, doc, not_exported, omitted_grants if for_git_history else None,
    )
    if for_git_history:
        doc["git_history"] = build_git_history(snapshot, id_to_table, id_to_column, omitted_grants)
    for key in list(doc):
        if not doc[key]:
            del doc[key]
    if not_exported:
        doc["not_exported"] = not_exported

    try:
        content = yaml.safe_dump(
            doc,
            default_flow_style=False,
            sort_keys=False,
            allow_unicode=True,
            width=120,
        )
    except yaml.YAMLError as exc:
        raise YamlExportUnsupportedError("A model value cannot be written to model YAML.") from exc
    if omitted_sections is not None:
        omitted_sections.update(model_omissions)
    return content


def project_to_yaml(
    project: dict[str, Any],
    connections: list[dict[str, Any]] | None = None,
    *,
    export_failures: list[dict[str, str]] | None = None,
) -> str:
    doc: dict[str, Any] = {
        "project": {
            "name": project.get("slug") or project.get("name", ""),
            "display_name": project.get("display_name", ""),
        },
    }

    if connections:
        doc["connections"] = [
            {
                "name": c.get("display_name") or c.get("name", ""),
                "type": c.get("connection_type", ""),
            }
            for c in sorted(connections, key=lambda x: x.get("display_name", ""))
        ]

    if export_failures:
        doc["export_failures"] = sorted(export_failures, key=lambda failure: failure["model"])

    return yaml.dump(
        doc,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
        width=120,
    )


def _build_not_exported(
    snapshot: dict[str, Any], *, original: bool = False,
    exported_attribute_ids: set[str] | None = None, omitted_sections: set[str] | None = None,
) -> list[str]:
    """Bug-6294: the honest list of what this export does NOT carry.

    Returns one plain sentence per thing the model actually has and the format
    cannot represent, so the loss is visible in the artifact itself rather than
    discovered after a re-import. An empty list (a model with none of these)
    produces no block at all.

    Deliberately DATA-DRIVEN off the snapshot: a section that exists but is
    empty says nothing, and a section this format later learns to carry is
    removed from ``_NOT_EXPORTED`` in the same change that teaches it.
    """
    lines: list[str] = []

    for key, description in _NOT_EXPORTED:
        if original and key == "model_alias_map":
            continue
        if original and key == "user_defined_attributes":
            description = (
                "user-defined attributes outside the exported calculated period dependency closure and inline hierarchy levels"
                if exported_attribute_ids else
                "user-defined attributes (derived columns), except the ones a date hierarchy level carries inline"
            )
        if key == "user_defined_attributes" and exported_attribute_ids:
            if all(str(row.get("id")) in exported_attribute_ids for row in snapshot.get(key) or []):
                continue
        if snapshot.get(key):
            lines.append(description)
            if omitted_sections is not None:
                omitted_sections.add(key)

    roles = {
        attribute.get("role")
        for hierarchy in snapshot.get("hierarchies") or []
        for level in hierarchy.get("levels") or []
        for attribute in level.get("attributes") or []
    }
    if COMPARISON_ROLE in roles:
        lines.insert(0, "hierarchy level comparison values")
    if "display" in roles:
        lines.append("hierarchy level display captions")
    if "filter" in roles:
        lines.append("hierarchy level filter attributes")

    if not original and any(h.get("segment_config") for h in snapshot.get("hierarchies") or []):
        lines.append("the generation settings of segmented hierarchies")
    measures = snapshot.get("measures") or []
    for field, description in _MEASURE_FIELDS_NOT_EXPORTED:
        if any(m.get(field) for m in measures):
            lines.append(description)

    # A measure or dimension marked invalid is DROPPED from the export
    # entirely, not merely stripped of a field — the strongest loss of all, and
    # it also breaks any variant whose base was invalid.
    dropped = [
        m.get("name")
        for m in measures
        if m.get("is_invalid")
    ] + [
        d.get("name")
        for d in (snapshot.get("dimensions") or [])
        if d.get("is_invalid")
    ]
    if dropped:
        lines.append(
            "measures/dimensions currently flagged invalid are omitted "
            "entirely: " + ", ".join(sorted(str(n) for n in dropped if n))
        )

    if lines:
        lines.insert(
            0,
            "This file carries the readable semantic model only. Re-importing "
            "it creates a model WITHOUT the following, which this format cannot "
            "represent:",
        )
    return lines


def _build_model_section(
    model: dict[str, Any],
    connection_name: str | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": model.get("slug") or model.get("name", ""),
        "display_name": model.get("display_name", ""),
    }
    if model.get("description"):
        out["description"] = model["description"]
    if connection_name:
        out["connection"] = connection_name
    refresh = model.get("refresh_strategy")
    if refresh:
        out["refresh"] = refresh
    max_agg = model.get("max_aggregates")
    if max_agg is not None:
        out["max_aggregates"] = max_agg
    for field in ("aggregations_enabled", "include_all_measures"):
        if field in model:
            out[field] = model[field]
    return out


def _build_tables(
    snapshot: dict[str, Any],
    table_names: dict[str, str],
    column_names: dict[str, tuple[str, str]],
) -> list[dict[str, Any]]:
    columns_by_table: dict[str, list[dict[str, Any]]] = {}
    for column in snapshot.get("columns", []):
        name = column["column_name"]
        data_type = column.get("data_type")
        table_id = column["model_table_id"]
        table_name = table_names.get(table_id)
        if not table_name:
            raise YamlExportUnsupportedError(f"Column '{name}' has an unresolved table.")
        if not isinstance(data_type, str) or not data_type.strip() or len(data_type) > 64:
            raise YamlExportUnsupportedError(
                f"Column '{table_name}.{name}' has no representable source type."
            )
        entry = {"name": name, "data_type": data_type}
        for field in ("description", "display_name", "source_collation"):
            if column.get(field) is not None:
                entry[field] = column[field]
        for field, key in (("is_primary_key", "primary_key"), ("is_hidden", "hidden")):
            if column.get(field):
                entry[key] = True
        if column.get("is_nullable") is False:
            entry["nullable"] = False
        if parent_id := column.get("alias_of_column_id"):
            parent = column_names.get(parent_id)
            if not parent:
                raise YamlExportUnsupportedError(
                    f"Column '{table_name}.{name}' has an unresolved alias source."
                )
            entry["alias_of"] = {"table": parent[0], "column": parent[1]}
        columns_by_table.setdefault(table_id, []).append(entry)
    tables = []
    for t in sorted(
        snapshot.get("tables", []),
        key=lambda x: (x.get("alias") or x.get("display_name") or ""),
    ):
        # Real ModelTable columns: alias (handle), physical_name (the
        # schema-qualified source reference), display_name, table_type.
        name = t.get("alias") or t.get("display_name") or t.get("physical_name", "")
        entry: dict[str, Any] = {"name": name}
        if parent_id := t.get("alias_of_table_id"):
            if not (parent := table_names.get(parent_id)):
                raise YamlExportUnsupportedError(f"Table alias '{name}' has an unresolved canonical table.")
            entry["alias_of"] = parent
        if t.get("display_name") and t["display_name"] != name:
            entry["display_name"] = t["display_name"]
        if columns := columns_by_table.get(t.get("id")):
            entry["columns"] = sorted(columns, key=lambda row: row["name"])
        source = t.get("physical_name") or ""
        if source and source != name:
            entry["source_table"] = source
        if t.get("description"):
            entry["description"] = t["description"]
        role = t.get("table_type")
        if role:
            entry["role"] = role
        tables.append(entry)
    return tables


def _build_joins(
    snapshot: dict[str, Any],
    id_to_table: dict[str, str],
    id_to_column: dict[str, tuple[str, str]],
    attribute_refs: dict[str, dict[str, str]],
) -> list[dict[str, Any]]:
    from shared.semantic.join_predicate import join_key_pairs

    columns = {str(column["id"]): column for column in snapshot.get("columns", [])}

    def operand(reference):
        if reference.kind == "user_defined":
            return {"attribute": attribute_refs[str(reference.id)]}
        column = columns[str(reference.id)]
        return {"column": column["column_name"], "data_type": column["data_type"],
                "hidden": bool(column.get("is_hidden")), "primary_key": bool(column.get("is_primary_key"))}

    joins = []
    for j in snapshot.get("joins", []):
        left_id = j.get("left_table_id", "")
        right_id = j.get("right_table_id", "")
        left_name = id_to_table.get(left_id, "")
        right_name = id_to_table.get(right_id, "")
        # ``type`` carries the join ORIENTATION (inner/left/right/full) and
        # ``cardinality`` the fan-out (one-to-many/...). They were ONE ORM
        # column until the join-orientation contract split them, so a value
        # written before the split can still be a cardinality token sitting in
        # ``join_type``; it is emitted in its human-friendly hyphenated form so
        # the deserialiser restores it exactly and never collapses it to a
        # default (Bug-1097). Anything else is emitted verbatim.
        raw_join_type = j.get("join_type", "inner")
        join_type = _JOIN_TYPE_MAP.get(raw_join_type, raw_join_type)
        raw_cardinality = j.get("cardinality")
        cardinality = (
            _JOIN_TYPE_MAP.get(raw_cardinality, raw_cardinality)
            if raw_cardinality
            else None
        )

        # Real Join ORM stores left_column_id / right_column_id; resolve to
        # table-qualified column names so the condition round-trips.
        left_col = id_to_column.get(j.get("left_column_id", ""), ("", ""))[1]
        right_col = id_to_column.get(j.get("right_column_id", ""), ("", ""))[1]
        condition = ""
        if left_col and right_col:
            condition = f"{left_name}.{left_col} = {right_name}.{right_col}"

        entry: dict[str, Any] = {
            "left": left_name,
            "right": right_name,
            "on": condition,
            "type": join_type,
        }
        if j.get("key_pairs") is not None:
            del entry["on"]
            entry["key_pairs"] = [
                {"left": operand(pair.left), "right": operand(pair.right)} for pair in join_key_pairs(j)
            ]
        if cardinality:
            entry["cardinality"] = cardinality
        # Bug-8615 phase G1: the modeller's population intent is model-defining
        # content and MUST survive a YAML export/import cycle. Omitted when it
        # is the default, so an untouched model's YAML is byte-identical to
        # before this field existed; the deserialiser restores the same default
        # for an absent key. Dropping it here would silently reset a
        # deliberately-declared ``population_defining`` join back to elidable on
        # the next import — a wrong-numbers path once phase G3 reads the flag.
        participation = j.get("population_participation")
        if participation and participation != DEFAULT_POPULATION_PARTICIPATION:
            entry["population_participation"] = participation
        # Provenance is model content too.  Preserve a non-default source even
        # when its value is the compatibility participation token; otherwise a
        # later introspection pass could overwrite an explicit manual choice.
        source = j.get("population_participation_source")
        if source and source != POPULATION_PARTICIPATION_SOURCE_DEFAULT:
            entry["population_participation_source"] = source
        joins.append(entry)
    return sorted(joins, key=lambda x: (x.get("left", ""), x.get("right", "")))


def _build_measures(
    snapshot: dict[str, Any],
    resolve_column,
    id_to_measure_name: dict[str, str],
    resolve_column_hidden,
    attribute_refs: dict[str, dict[str, str]],
    hierarchy_names: dict[str, str] | None,
) -> list[dict[str, Any]]:
    measures = []
    for m in sorted(snapshot.get("measures", []), key=lambda x: x.get("name", "")):
        if m.get("is_invalid"):
            continue
        entry: dict[str, Any] = {"name": m.get("name", "")}
        if m.get("display_name"):
            entry["display_name"] = m["display_name"]
        if m.get("description"):
            entry["description"] = m["description"]

        col = resolve_column(m.get("source_column_id"))
        if col:
            entry["table"] = col[0]
            entry["column"] = col[1]

        if hierarchy_names is not None and (attribute_id := m.get("user_defined_attribute_id")):
            entry["attribute"] = attribute_refs[str(attribute_id)]
        if hierarchy_names is not None and (hierarchy_id := m.get("hierarchy_id")):
            if not (hierarchy := hierarchy_names.get(str(hierarchy_id))):
                raise YamlExportUnsupportedError(
                    f"Measure '{entry['name']}' has an unresolved hierarchy binding."
                )
            entry["hierarchy"] = hierarchy

        if m.get("expression"):
            entry["expression"] = m["expression"]
            # Bug-6294: calc_agg_mode is REQUIRED for a calculated measure at the
            # create API and it changes the NUMBER — 'expression_as_written'
            # combines pre-aggregated measures, 'per_row_then_aggregate'
            # evaluates at fact grain and then aggregates. Dropping it made the
            # re-imported measure compute something different from the one that
            # was exported.
            #
            # Emitted only when the snapshot carries an explicit mode. A measure
            # with a NULL calc_agg_mode (predates the field) is deliberately
            # exported WITHOUT calc_mode rather than fabricating a default the
            # modeller never chose; the deserialiser then applies the documented
            # historical default with a surfaced warning (Bug-9390), so the
            # result-affecting assumption is visible instead of silent.
            if m.get("calc_agg_mode"):
                entry["calc_mode"] = m["calc_agg_mode"]

        agg = m.get("default_agg", "sum")
        if not m.get("expression"):
            entry["aggregation"] = agg

        if m.get("format"):
            entry["format"] = m["format"]
        if m.get("display_folder"):
            entry["folder"] = m["display_folder"]

        # Bug-6294 + Bug-8257: additivity decides whether a consumer may SUM the
        # measure (client-side pivot totals, aggregate rollup planning). The ORM
        # column is NOT NULL defaulting to True, so omitting it here reset every
        # non-additive measure to summable on re-import — silent wrong numbers.
        # Emitted only when False so a plain additive measure keeps a clean file.
        if m.get("is_additive") is False:
            entry["additive"] = False
        if m.get("non_additive_declared") is True:
            entry["non_additive_declared"] = True

        # Bug-6294: a hidden measure silently becoming visible on re-import is an
        # exposure, not a cosmetic loss.
        if m.get("is_hidden") is True or resolve_column_hidden(m.get("source_column_id")):
            entry["hidden"] = True

        if m.get("semi_additive_behavior"):
            entry["semi_additive"] = m["semi_additive_behavior"]

        # The default date dimension changes the number of a semi-additive
        # measure and of every time variant of the measure, so it travels
        # with the measure: by table and column, or by the calculated
        # attribute it is built from. A time variant has no date of its own
        # (it works from its base measure's), so none is written for it.
        date_column = resolve_column(m.get("date_dimension_column_id"))
        date_attribute = (attribute_refs or {}).get(
            str(m.get("date_dimension_uda_id") or "")
        )
        if is_time_variant(m):
            pass
        elif date_column:
            entry["default_date"] = {"table": date_column[0], "column": date_column[1]}
        elif date_attribute:
            entry["default_date"] = {"attribute": dict(date_attribute)}

        if m.get("variant_kind"):
            entry["variant"] = m["variant_kind"]
            # Carry the base-measure linkage by NAME so the variant
            # round-trips (Bug-1099). The deserialiser resolves this name to
            # the base measure's new id in a second pass (the same name-based
            # resolution already used for personas and table.column refs).
            base_name = id_to_measure_name.get(m.get("variant_of_measure_id", ""))
            if base_name:
                entry["variant_of"] = base_name
            if m.get("variant_n") is not None:
                entry["variant_n"] = m["variant_n"]

        measures.append(entry)
    return measures


def _build_dimensions(
    snapshot: dict[str, Any],
    resolve_column,
    resolve_column_type,
    resolve_column_primary_key,
    resolve_column_hidden,
    attribute_refs: dict[str, dict[str, str]] | None = None,
    *, original: bool = False,
) -> list[dict[str, Any]]:
    dimensions = []
    for d in sorted(snapshot.get("dimensions", []), key=lambda x: x.get("name", "")):
        if d.get("is_invalid") or (not original and d.get("calc_expression")):
            continue
        entry: dict[str, Any] = {"name": d.get("name", "")}
        if d.get("display_name"):
            entry["display_name"] = d["display_name"]
        if d.get("description"):
            entry["description"] = d["description"]

        col = resolve_column(d.get("source_column_id"))
        if col:
            entry["table"] = col[0]
            entry["column"] = col[1]

        col_type = resolve_column_type(d.get("source_column_id"))
        attribute_id = str(d.get("user_defined_attribute_id") or "")
        if attribute_id in (attribute_refs or {}):
            entry["attribute"] = attribute_refs[attribute_id]
            attribute = next(row for row in snapshot.get("user_defined_attributes", []) if str(row.get("id")) == attribute_id)
            col_type = attribute.get("output_data_type") or ""
        if d.get("is_time_dim"):
            entry["type"] = "date"
        else:
            entry["type"] = _DIM_TYPE_MAP.get(col_type, "text")
            # Bug-6294: ``type: date`` was doing double duty as both the column
            # type AND the is_time_dim flag, so a NON-time dimension sitting on a
            # date column round-tripped as a TIME dimension — a real semantic
            # change (time dimensions drive the calendar/variant resolution).
            # Declare the flag explicitly for that one ambiguous case; the
            # deserialiser prefers it over the type inference when present.
            if _DIM_TYPE_MAP.get(col_type) == "date":
                entry["time"] = False

        if not original and d.get("time_grain") is not None:
            entry["time_grain"] = d["time_grain"]
        if d.get("display_folder"):
            entry["folder"] = d["display_folder"]
        if resolve_column_primary_key(d.get("source_column_id")):
            entry["primary_key"] = True
        # Bug-6294: same exposure as the measure ``hidden`` flag. The format
        # specification already documented this field; the code never wrote it.
        if resolve_column_hidden(d.get("source_column_id")):
            entry["hidden"] = True

        dimensions.append(entry)
    return dimensions


def _build_hierarchies(
    snapshot: dict[str, Any],
    id_to_column: dict[str, tuple[str, str]],
    attribute_refs: dict[str, dict[str, str]] | None = None,
    *, original: bool = False,
) -> list[dict[str, Any]]:
    if original:
        attributes = {str(row.get("id", "")): row for row in snapshot.get("user_defined_attributes", [])}
        sources = {}
        for row in snapshot.get("uda_column_refs", []):
            if (ref := id_to_column.get(row.get("column_id"))) and all(ref):
                sources.setdefault(str(row.get("attribute_id")), ".".join(ref))

    hierarchies = []
    for h in sorted(snapshot.get("hierarchies", []), key=lambda x: x.get("name", "")):
        entry: dict[str, Any] = {"name": h.get("name", "")}
        if h.get("display_name"):
            entry["display_name"] = h["display_name"]
        if h.get("description"):
            entry["description"] = h["description"]

        # Real HierarchyDefinition column is `type`
        # (explicit | date_embedded | segment).
        htype = h.get("type", "explicit")
        entry["type"] = htype
        if h.get("dimension_kind"):
            entry["dimension_kind"] = h["dimension_kind"]
        date_config = h.get("date_config") if isinstance(h.get("date_config"), dict) else {}
        if date_config.get("source_attribute_source") == "user_defined_attribute":
            reference = (attribute_refs or {}).get(str(date_config.get("source_attribute_id") or ""))
            if reference is None:
                raise YamlCalculatedPeriodUnsupportedError(f"Hierarchy {h.get('name', '')!r} has an unresolved calculated period date dependency.")
            entry["period_date"] = {"attribute": reference}
        if date_config.get("source_attribute_source") == "physical_column":
            period = id_to_column.get(str(date_config.get("source_attribute_id") or ""), (None, None))
            if period[0] and period[1]:
                entry["period_date"] = f"{period[0]}.{period[1]}"

        if htype == "date_embedded":
            entry["type"] = "date"
        # Bug-10838: the calendar and its fiscal start month belong to the
        # hierarchy whatever its period date is (a physical column, a
        # calculated field, or none); without them a fiscal hierarchy comes
        # back as a January-to-December one.
        if h.get("calendar_type"):
            entry["calendar"] = h["calendar_type"]
        if h.get("fiscal_year_start_month") is not None:
            entry["fiscal_year_start_month"] = h["fiscal_year_start_month"]
        # Bug-11000: the modeller's choice of the model's default time
        # hierarchy. Written only on the chosen one.
        if h.get("is_default_time"):
            entry["default_time_hierarchy"] = True

        level_list = []
        for level in sorted(h.get("levels", []), key=lambda row: row.get("ordinal", 0)):
            level_entry: dict[str, Any] = {"name": level.get("name", "")}
            key_source = level.get("key_attribute_source")
            key_id = level.get("key_attribute_id")
            if key_source == "physical_column":
                if (ref := id_to_column.get(key_id)) and (not original or all(ref)):
                    level_entry["column"] = f"{ref[0]}.{ref[1]}"
            elif key_source == "user_defined_attribute":
                if reference := (attribute_refs or {}).get(str(key_id)):
                    level_entry["attribute"] = reference
                elif original:
                    attribute = attributes.get(str(key_id), {})
                    level_entry["derived"] = True
                    if source := sources.get(str(key_id)):
                        level_entry["from"] = source
                    for key, label in (("name", "attribute"), ("expression", "expression"), ("output_data_type", "output_type")):
                        if attribute.get(key):
                            level_entry[label] = attribute[key]

            for field, yaml_key in (
                ("time_unit", "grain"), ("key_encoding", "key_encoding"),
                ("description", "description"), ("allowed_time_calcs", "allowed_time_calcs"),
            ):
                if original and (
                    len(level_entry) == 1 or field not in ("time_unit", "key_encoding") or not level.get(field)
                ):
                    continue
                if level.get(field) is not None:
                    level_entry[yaml_key] = level[field]
            level_list.append(level_entry)

        entry["levels"] = level_list
        hierarchies.append(entry)
    return hierarchies


def _build_calculated_attributes(snapshot, *, original: bool):
    """Carry the existing resolver's complete closure with stable table/name refs."""
    from shared.semantic.join_predicate import join_key_pairs
    from shared.semantic.uda_expansion import expand_uda_expression
    udas = {str(row.get("id")): row for row in snapshot.get("user_defined_attributes", [])}
    columns = {str(row.get("id")): row for row in snapshot.get("columns", [])}
    tables = {str(row.get("id")): row for row in snapshot.get("tables", [])}
    roots = set()
    # Bug-10856: what the file must carry faithfully (a period date, a level
    # with a declared key format) fails the export when it cannot be resolved.
    # Any other level whose calculated field is stale is exported by name, as
    # before, and listed under ``not_exported``.
    period_required = set()
    field_required = set()
    # A join keyed on a calculated attribute cannot be carried without it.
    for join in snapshot.get("joins", []):
        if join.get("key_pairs") is not None:
            field_required.update(
                str(reference.id) for pair in join_key_pairs(join)
                for reference in (pair.left, pair.right) if reference.kind == "user_defined"
            )
    level_names: dict[str, list[str]] = {}
    for hierarchy in snapshot.get("hierarchies", []):
        # A declared key can be shared by physical-date and calculated-date
        # hierarchies. Export its identity once through the existing reference
        # inventory; inline copies otherwise become duplicate UDA rows on import.
        for level in hierarchy.get("levels", []):
            if level.get("key_attribute_source") != "user_defined_attribute":
                continue
            key = str(level.get("key_attribute_id"))
            roots.add(key)
            level_names.setdefault(key, []).append(
                f"{hierarchy.get('name', '')}.{level.get('name', '')}"
            )
            if level.get("key_encoding"):
                period_required.add(key)
        config = hierarchy.get("date_config") or {}
        if config.get("source_attribute_source") == "user_defined_attribute":
            roots.add(str(config.get("source_attribute_id")))
            period_required.add(str(config.get("source_attribute_id")))
    # A measure's default date dimension may be a calculated field; the file
    # carries it so the measure keeps its date on import.
    for measure in snapshot.get("measures", []):
        if measure.get("date_dimension_uda_id") and not measure.get("is_invalid"):
            roots.add(str(measure["date_dimension_uda_id"]))
            period_required.add(str(measure["date_dimension_uda_id"]))
    for field in (*snapshot.get("dimensions", []), *snapshot.get("measures", [])):
        if field.get("user_defined_attribute_id") and not (field.get("is_invalid") or field.get("calc_expression")):
            field_required.add(str(field["user_defined_attribute_id"]))
    if not original:
        roots.update(field_required)
    dependencies = set()
    unresolved_levels: list[str] = []
    try:
        for root in sorted(roots):
            own: set = set()
            try:
                attribute = udas[root]
                table = tables[str(attribute.get("table_id"))]
                expand_uda_expression(attribute, udas.values(), columns.values(), owner_table=table, dependencies=own)
            except (ValueError, KeyError) as exc:
                if root in period_required:
                    raise YamlCalculatedPeriodUnsupportedError(
                        f"YAML cannot resolve the complete calculated period date dependencies: {exc}"
                    ) from exc
                if root in field_required:
                    raise YamlExportUnsupportedError(
                        f"YAML cannot resolve a calculated field's dependencies: {exc}"
                    ) from exc
                unresolved_levels.extend(level_names.get(root, []))
                continue
            dependencies.update(own)
        selected = {key for kind, key in dependencies if kind == "user_defined_attribute"}
        entries, references = [], {}
        for key in sorted(selected, key=lambda key: (
                str(tables[str(udas[key].get("table_id"))].get("alias") or tables[str(udas[key].get("table_id"))].get("display_name")
                    or tables[str(udas[key].get("table_id"))].get("physical_name")), str(udas[key].get("name")))):
            attribute = udas[key]
            table = tables[str(attribute.get("table_id"))]
            table_name = table.get("alias") or table.get("display_name") or table.get("physical_name")
            if not table_name or not attribute.get("name"):
                raise ValueError("A calculated attribute needs stable table and attribute names.")
            reference = {"table": table_name, "name": attribute["name"]}
            references[key] = reference
            own_dependencies = set()
            expand_uda_expression(attribute, udas.values(), columns.values(), owner_table=table, dependencies=own_dependencies)
            column_rows = [columns[column] for kind, column in own_dependencies if kind == "physical_column"]
            entry = {**reference, "expression": attribute["expression"], "output_type": attribute["output_data_type"],
                     "validated": bool(attribute.get("validated")), "generated": bool(attribute.get("is_generated")),
                     "columns": [{"name": column["column_name"], "data_type": column["data_type"],
                                  "hidden": bool(column.get("is_hidden")), "primary_key": bool(column.get("is_primary_key"))}
                                 for column in sorted(column_rows, key=lambda row: str(row.get("column_name")))]}
            if attribute.get("description"):
                entry["description"] = attribute["description"]
            entries.append(entry)
        return entries, references, sorted(unresolved_levels)
    except YamlExportUnsupportedError:
        raise
    except (ValueError, KeyError) as exc:
        raise YamlExportUnsupportedError(f"YAML cannot export the calculated attributes: {exc}") from exc


def _build_personas(
    snapshot: dict[str, Any],
    doc: dict[str, Any],
    not_exported: list[str],
    omitted_grants: dict | None = None,
) -> list[dict[str, Any]]:
    from shared.security.persona_filter_keys import PERSONA_FILTER_ID_SNAPSHOT_VERSION

    fields = (
        ("dimension", "dimensions"), ("measure", "measures"), ("hierarchy", "hierarchies"),
    )
    names_by_id = {
        section: {str(row["id"]): row["name"] for row in snapshot.get(section, []) if row.get("id") and row.get("name")}
        for _, section in fields
    }
    exported_names = {section: {row["name"] for row in doc[section]} for _, section in fields}
    # A variant without a base in the file is skipped on import.
    skipped_variants = {
        row["name"] for row in doc["measures"]
        if yaml_variant_missing_base(row, exported_names["measures"])
    }
    exported_names["measures"].difference_update(skipped_variants)

    personas = []
    for p in sorted(snapshot.get("personas", []), key=lambda x: x.get("slug", "")):
        entry: dict[str, Any] = {
            "name": p.get("slug") or p.get("name", ""),
        }
        # The persona's display name is ``name`` in the snapshot; keep it when
        # it differs from the slug so a round trip does not lose it (and the
        # locked built-in "Technical" name survives, Bug-10649).
        _display = p.get("display_name") or p.get("name")
        if _display and _display != entry["name"]:
            entry["display_name"] = _display
        if p.get("description"):
            entry["description"] = p["description"]

        default_filters = p.get("default_filters")
        if default_filters:
            filters = {}
            legacy = int(snapshot.get("schema_version", 1)) < PERSONA_FILTER_ID_SNAPSHOT_VERSION
            for key, value in default_filters.items():
                if key.startswith("@"):
                    if omitted_grants is None:
                        raise YamlExportUnsupportedError(
                            f"Persona {entry['name']!r}: use a model snapshot to export parameter override {key!r}"
                        )
                    filters[key] = value
                    continue
                name = key if legacy else names_by_id["dimensions"].get(key)
                if not name or name.startswith("@") or name not in exported_names["dimensions"]:
                    if omitted_grants is None:
                        raise YamlExportUnsupportedError(
                            f"Persona {entry['name']!r}: default filter dimension {key!r} cannot be exported"
                        )
                    # Preserve authored policy in history even if it cannot be
                    # represented as an importable model definition.
                    filters = default_filters
                    break
                filters[name] = value
            entry["filters"] = filters

        for kind, section in fields:
            allowed_ids = p.get(f"included_{kind}_ids") or []
            if not allowed_ids:
                continue
            known_names = names_by_id[section]
            included = []
            omitted = []
            for field_id in map(str, allowed_ids):
                name = known_names.get(field_id)
                if name and name in exported_names[section]:
                    included.append(name)
                else:
                    omitted.append(name or "unknown field")
            if included:
                entry[f"allowed_{section}"] = sorted(included)
            else:
                entry[f"no_{kind}_access"] = True
            if omitted:
                if omitted_grants is not None:
                    omitted_grants.setdefault(entry["name"], {})[section] = sorted(
                        name if (name := known_names.get(field_id)) else f"Unresolved ID {field_id}"
                        for field_id in map(str, allowed_ids)
                        if known_names.get(field_id) not in exported_names[section]
                    )
                not_exported.append(
                    f"Persona '{entry['name']}' {kind} allow-list entries omitted: "
                    + ", ".join(sorted(omitted))
                )

        audience_roles = p.get("audience_roles") or []
        if audience_roles:
            entry["audience_roles"] = list(audience_roles)

        # The persona's access settings travel with it so a round trip keeps
        # them (the built-in Technical persona shows hidden columns). Written
        # only when set; absent reads back as false.
        for flag in ("includes_hidden_columns", "bypass_row_security",
                     "no_measure_access", "no_dimension_access", "no_hierarchy_access"):
            if p.get(flag) is True:
                entry[flag] = True

        personas.append(entry)
    return personas
