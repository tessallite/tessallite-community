"""Map parsed AtScale SML project to Tessallite project bundle format.

Converts SmlParseResult into the same JSON structure that
parse_model_yaml / parse_project_yaml produce, so the existing
project_rehydrator can consume it directly.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from shared.importers.atscale_parser import (
    SmlCalculation,
    SmlConnection,
    SmlDataset,
    SmlDimension,
    SmlMetric,
    SmlModel,
    SmlParseResult,
    SmlRelationship,
)
from shared.importers.filtered_measures import attribute_output_type
from shared.importers.import_warnings import (
    ImportWarningResponse,
    extend_known_import_warnings,
    make_import_warning,
)
from shared.model_snapshot.slug_utils import slugify
from shared.schemas.measure_formats import canonical_format
from shared.semantic.join_keyword import split_join_token
from shared.semantic.model_validator import measure_attribute_type_error
from shared.model_defaults import DEFAULT_INCLUDE_ALL_MEASURES

# An SML relationship is fact -> dimension: many fact rows to one dimension
# row. Derived once, through the shared classifier, so the orientation and the
# cardinality can never disagree here.
_ATSCALE_JOIN_TYPE, _ATSCALE_CARDINALITY = split_join_token("many_to_one")


_CALC_METHOD_MAP: dict[str, str] = {
    "sum": "sum",
    "count": "count",
    "count distinct": "count_distinct",
    "count non-null": "count",
    "estimated count distinct": "count_distinct",
    "count_distinct": "count_distinct",
    # Bug-6591: emit the CANONICAL default_agg tokens the runtime understands
    # (VALID_DEFAULT_AGGS: sum/avg/min/max/count/count_distinct + pNN). The
    # previous values "average"/"median"/"percentile" were non-canonical and
    # passed the import gate (which only checked semi_additive_behavior) but
    # failed LATE at query time (AVERAGE(x)/MEDIAN(x) — no such SQL function).
    "average": "avg",
    "avg": "avg",
    "minimum": "min",
    "min": "min",
    "maximum": "max",
    "max": "max",
    # median == the exact 50th percentile → the p50 quantile stat.
    "median": "p50",
    # NOTE: a bare "percentile" carries no fraction here, so it cannot resolve
    # to a specific pNN. It is intentionally absent so _resolve_calc_method
    # imports it as a disabled measure rather than guessing a percentile.
}

# F-020-08: statistical aggregations Tessallite cannot represent. They are
# deliberately NOT in _CALC_METHOD_MAP so they fall to the warning path in
# _resolve_calc_method, which imports them as DISABLED measures: default_agg is
# reset to the NOT-NULL column default "sum" AND is_invalid is set with a
# reason (see _resolve_calc_method returning ("sum", reason) and the caller
# setting is_invalid=invalid_reason is not None). The disabled flag — not the
# agg token — is what marks the measure unusable; without it a stddev would map
# to a silently wrong SUM (e.g. stddev of 10,20,30 → 8.16 expected, SUM → 60).
# The snapshot rehydrator mirrors this exact convention for unresolvable legacy
# default_agg tokens (rehydrator._validate_measure_enums).
_UNREPRESENTABLE_METHODS: frozenset[str] = frozenset({
    "stddev_pop", "stddev_samp", "var_pop", "var_samp",
})

# AtScale semi-additive position → valid Tessallite semi_additive_behavior
# enum (F-020-09). The previous code wrote f"{position}_value" (e.g.
# "last_value"), an invalid enum the rewriter could not interpret.
_SEMI_ADDITIVE_POSITION_MAP: dict[str, str] = {
    "last": "last_non_empty",
    "first": "first_non_empty",
    "min": "min",
    "max": "max",
    "average": "avg_of_children",
}


@dataclass
class MapResult:
    bundle: dict[str, Any]
    warnings: list[ImportWarningResponse] = field(default_factory=list)


# Bug-5939 (F-020-03): normalise a free-text AtScale platform/connection
# label to one of Tessallite's ALLOWED_CONNECTION_TYPES
# (shared.schemas.connection_type). Ordered so more specific tokens are
# checked before shorter ones that could collide (e.g. "sql server" before
# a bare "sql").
_PLATFORM_KEYWORD_MAP: list[tuple[str, str]] = [
    ("bigquery", "bigquery"),
    ("big query", "bigquery"),
    ("snowflake", "snowflake"),
    ("redshift", "redshift"),
    ("databricks", "databricks"),
    ("spark", "hadoop_spark"),
    ("hive", "hadoop_spark"),
    ("sql server", "sqlserver"),
    ("sqlserver", "sqlserver"),
    ("mssql", "sqlserver"),
    ("azure synapse", "sqlserver"),
    ("postgres", "postgresql"),  # matches both "postgres" and "postgresql"
]



def _format_token(raw: str | None, metric: str, warnings: list) -> str | None:
    """AtScale stores spreadsheet patterns; Tessallite stores format tokens
    (Bug-13300). A pattern no token displays is dropped with a warning."""
    if not raw:
        return None
    token = canonical_format(raw)
    if token is None:
        warnings.append(make_import_warning(
            code="atscale.format_unmapped",
            params={"metric": metric, "format": raw},
            detail=f"Format '{raw}' of '{metric}' has no Tessallite format; the measure is imported unformatted",
        ))
    return token

def _detect_connector_type(conn: SmlConnection | None) -> tuple[str, bool]:
    """Return (connector_type, confident) for a parsed SmlConnection.

    Bug-5939: the AtScale mapper previously always stamped
    ``source_type: "postgresql"`` regardless of the actual platform,
    misleading operators reviewing a Snowflake/BigQuery/Databricks import.
    Tries the explicit ``platform`` field the parser captures first (any of
    several plausible SML key spellings — AtScale's public schema isn't
    consistent across connector versions), then falls back to matching
    known platform keywords in the connection's unique_name/label (AtScale
    projects conventionally name connections after their platform, e.g.
    "Snowflake" or "Postgres"). Returns ``("postgresql", False)`` when
    neither signal resolves — the caller must then mark the resulting
    data source as an unconfigured placeholder and warn, not present it as
    a confirmed PostgreSQL source.
    """
    if conn is None:
        return "postgresql", False
    candidates = [conn.platform, conn.unique_name, conn.label]
    for text in candidates:
        if not text:
            continue
        lowered = text.lower()
        for keyword, connector in _PLATFORM_KEYWORD_MAP:
            if keyword in lowered:
                return connector, True
    return "postgresql", False


def map_atscale_to_tessallite(
    parsed: SmlParseResult,
    project_name: str = "atscale-import",
    project_display_name: str = "AtScale Import",
) -> MapResult:
    warnings: list[ImportWarningResponse] = []
    extend_known_import_warnings(warnings, parsed.warnings)
    gen = _id_gen()

    dataset_map = {ds.unique_name: ds for ds in parsed.datasets}
    dimension_map = {d.unique_name: d for d in parsed.dimensions}
    metric_map = {m.unique_name: m for m in parsed.metrics}
    calc_map = {c.unique_name: c for c in parsed.calculations}
    conn_map = {c.unique_name: c for c in parsed.connections}

    # Resolve default schema and connector type from the first SML
    # connection referenced by datasets (Bug-5939: previously schema-only).
    default_schema = ""
    default_source_type = "postgresql"
    source_type_confident = False
    for ds in parsed.datasets:
        if ds.connection_id and ds.connection_id in conn_map:
            conn = conn_map[ds.connection_id]
            if conn.schema and not default_schema:
                default_schema = conn.schema
            detected_type, confident = _detect_connector_type(conn)
            if confident:
                default_source_type = detected_type
                source_type_confident = True
                if default_schema:
                    break
    if not source_type_confident and parsed.connections:
        # No dataset resolved a confident connector; try any parsed
        # connection object directly (covers bundles where datasets
        # reference connections by an id the parser didn't resolve).
        for conn in parsed.connections:
            detected_type, confident = _detect_connector_type(conn)
            if confident:
                default_source_type = detected_type
                source_type_confident = True
                break
    if not source_type_confident:
        warnings.append(make_import_warning(
            code="atscale.connection_type_unresolved",
            params={},
            detail=(
                "Could not determine the source database platform from the "
                "AtScale connection metadata; the imported data source is "
                "marked as an unconfigured placeholder (defaulted to "
                "postgresql) — set the correct connection type before use."
            ),
        ))

    models_out: list[dict[str, Any]] = []

    for sml_model in parsed.models:
        snap = _map_model(
            sml_model, dataset_map, dimension_map, metric_map, calc_map,
            gen, warnings, default_schema=default_schema,
            source_type=default_source_type,
            source_type_confident=source_type_confident,
        )
        models_out.append(snap)

    if not models_out and parsed.metrics:
        snap = _map_standalone_metrics(
            parsed.metrics, parsed.calculations, dataset_map, gen, warnings,
            default_schema=default_schema,
            source_type=default_source_type,
            source_type_confident=source_type_confident,
        )
        models_out.append(snap)

    bundle: dict[str, Any] = {
        "schema_version": 1,
        "export_format": "tessallite-project/v1",
        "project": {
            "slug": _slugify(project_name),
            "display_name": project_display_name,
        },
        "connections": [],
        "models": models_out,
    }

    return MapResult(bundle=bundle, warnings=warnings)


def _map_model(
    sml_model: SmlModel,
    dataset_map: dict[str, SmlDataset],
    dimension_map: dict[str, SmlDimension],
    metric_map: dict[str, SmlMetric],
    calc_map: dict[str, SmlCalculation],
    gen, warnings: list[ImportWarningResponse],
    default_schema: str = "",
    source_type: str = "postgresql",
    source_type_confident: bool = False,
) -> dict[str, Any]:
    model_id = gen()
    source_id = gen()

    resolved_metrics = [
        metric_map[ref] for ref in sml_model.metric_refs
        if ref in metric_map
    ]
    tables = _ModelTables(model_id, source_id, gen, dataset_map)
    for ds_name in _identify_fact_datasets(sml_model.relationships, resolved_metrics):
        tables.add(ds_name, "fact", "fact", warnings)

    dims_out: list[dict[str, Any]] = []
    hier_out: list[dict[str, Any]] = []
    used_dims = _get_all_dimensions(sml_model.relationships, sml_model.dimension_refs)
    for dim_name in used_dims:
        dim = dimension_map.get(dim_name)
        if not dim:
            warnings.append(make_import_warning(
                code="atscale.dimension_reference_missing",
                params={"dimension": dim_name, "model": sml_model.unique_name},
                detail=f"Dimension reference '{dim_name}' in model '{sml_model.unique_name}' was not found.",
            ))
            continue

        for la in dim.level_attributes:
            tables.add(la.dataset, "dim_detail", "dimension", warnings)

        first_level = dim.level_attributes[0] if dim.level_attributes else None
        dim_entry: dict[str, Any] = {
            "id": gen(),
            "model_id": model_id,
            "name": dim.unique_name,
            "display_name": dim.label or dim.unique_name,
            "description": dim.description or None,
            "display_folder": _dimension_folder(dim, warnings),
            "is_time_dim": dim.dim_type == "time",
        }
        tables.bind(
            dim_entry, first_level.dataset if first_level else "",
            first_level.name_column if first_level else "",
        )
        dims_out.append(dim_entry)
        la_map = {la.unique_name: la for la in dim.level_attributes}
        for hier in dim.hierarchies:
            h_id = gen()
            levels_out = []
            skipped_levels = []
            for lvl in hier.levels:
                la = la_map.get(lvl)
                if la and len(la.key_columns or ()) > 1:
                    hierarchy_name = hier.unique_name or dim.unique_name
                    warnings.append(make_import_warning(
                        code="atscale.composite_level_skipped",
                        params={"hierarchy": hierarchy_name, "level": lvl},
                        detail=(
                            f"Level '{lvl}' in hierarchy '{hierarchy_name}' "
                            "was skipped because it uses a multi-column key."
                        ),
                    ))
                    continue
                key_id, key_source = (None, "physical_column")
                name_id, name_source = (None, "physical_column")
                if la:
                    if la.key_columns:
                        key_id, key_source = tables.source(la.dataset, la.key_columns[0])
                    if la.name_column:
                        name_id, name_source = tables.source(la.dataset, la.name_column)
                if key_id is None:
                    skipped_levels.append(lvl)
                    continue
                lvl_entry: dict[str, Any] = {
                    "id": gen(),
                    "hierarchy_id": h_id,
                    "name": lvl,
                    "ordinal": len(levels_out),
                    "key_attribute_id": key_id,
                    "key_attribute_source": key_source,
                    "time_unit": la.time_unit if la else None,
                }
                if name_id and name_id != key_id:
                    lvl_entry["attributes"] = [{
                        "id": gen(),
                        "level_id": lvl_entry["id"],
                        "attribute_id": name_id,
                        "attribute_source": name_source,
                        "role": "display",
                    }]
                levels_out.append(lvl_entry)
            if skipped_levels:
                hierarchy_name = hier.unique_name or dim.unique_name
                warnings.append(make_import_warning(
                    code="atscale.hierarchy_levels_skipped",
                    params={
                        "hierarchy": hierarchy_name,
                        "dimension": dim.unique_name,
                        "count": len(skipped_levels),
                    },
                    detail=(
                        f"Hierarchy '{hierarchy_name}' in dimension "
                        f"'{dim.unique_name}': skipped levels {skipped_levels} — "
                        "source column could not be resolved"
                    ),
                ))
            if not levels_out:
                continue
            hier_out.append({
                "id": h_id,
                "model_id": model_id,
                "name": hier.unique_name or dim.unique_name,
                "type": "explicit",
                "dimension_kind": "time" if dim.dim_type == "time" else None,
                "calendar_type": "standard" if dim.dim_type == "time" else None,
                "levels": levels_out,
            })

    measures_out: list[dict[str, Any]] = []
    for ref_name in sml_model.metric_refs:
        metric = metric_map.get(ref_name)
        calc = calc_map.get(ref_name)
        if metric:
            row = _metric_measure(
                metric, sml_model.metric_folders.get(ref_name),
                tables, model_id, gen, warnings,
            )
            if row is not None:
                measures_out.append(row)
        elif calc:
            # An MDX calculation has no Tessallite expression to import; a
            # calculated measure without one is refused, so it is named only.
            warnings.append(make_import_warning(
                code="atscale.calculation_manual",
                params={"metric": calc.unique_name},
                detail=(
                    f"Calculated metric '{calc.unique_name}' uses MDX "
                    "expression — create a calculated measure manually in "
                    "Tessallite"
                ),
            ))
        else:
            warnings.append(make_import_warning(
                code="atscale.metric_reference_missing",
                params={"metric": ref_name},
                detail=f"Metric ref '{ref_name}' not found in project",
            ))

    joins_out: list[dict[str, Any]] = []
    for rel in sml_model.relationships:
        if not rel.to_dimension or not rel.from_join_columns:
            continue
        if rel.role_play:
            # A role-played relationship is a dimension alias in Tessallite;
            # the join is imported as declared and the role is named.
            warnings.append(make_import_warning(
                code="atscale.role_play_manual",
                params={"join": rel.unique_name or "unnamed", "role": rel.role_play},
                detail=(
                    f"Relationship '{rel.unique_name}' plays role "
                    f"'{rel.role_play}' of dimension '{rel.to_dimension}'. "
                    "Recreate the role as a dimension alias."
                ),
            ))

        # Resolve right side via the dimension's level_attributes
        dim = dimension_map.get(rel.to_dimension)
        target_la = None
        if dim:
            if rel.to_level:
                for la in dim.level_attributes:
                    if la.unique_name == rel.to_level:
                        target_la = la
                        break
            if not target_la and dim.level_attributes:
                target_la = dim.level_attributes[0]

        if len(rel.from_join_columns) > 1 or (target_la and len(target_la.key_columns or ()) > 1):
            warnings.append(make_import_warning(
                code="atscale.composite_join_skipped",
                params={"join": rel.unique_name or "unnamed"},
                detail=f"Join '{rel.unique_name}' was skipped because it uses a multi-column key.",
            ))
            continue

        left_tid = tables.table_ids.get(rel.from_dataset)
        left_cid = tables.physical(rel.from_dataset, rel.from_join_columns[0])
        right_tid = None
        right_cid = None
        if target_la and target_la.dataset and target_la.key_columns:
            right_tid = tables.table_ids.get(target_la.dataset)
            right_cid = tables.physical(target_la.dataset, target_la.key_columns[0])

        if not all([left_tid, left_cid, right_tid, right_cid]):
            warnings.append(make_import_warning(
                code="atscale.join_skipped",
                params={"join": rel.unique_name or "unnamed"},
                detail=(
                    f"Join '{rel.unique_name}' skipped — could not resolve "
                    f"physical table/column IDs for {rel.from_dataset} -> "
                    f"{rel.to_dimension}"
                ),
            ))
            continue

        joins_out.append({
            "id": gen(),
            "model_id": model_id,
            "left_table_id": left_tid,
            "left_column_id": left_cid,
            "right_table_id": right_tid,
            "right_column_id": right_cid,
            # An SML relationship runs from a fact dataset to a dimension, so
            # its CARDINALITY is many-to-one. Orientation is a separate field
            # (join-orientation contract, invariant 3); ``split_join_token``
            # derives the orientation that preserves the many side (the fact),
            # so the import lands a real join type instead of parking a
            # cardinality label in the field that decides which rows survive.
            "join_type": _ATSCALE_JOIN_TYPE,
            "cardinality": _ATSCALE_CARDINALITY,
        })

    return _snapshot(
        model_id, source_id, gen,
        slug=_slugify(sml_model.unique_name),
        display_name=sml_model.label or sml_model.unique_name,
        tables=tables, joins=joins_out, dimensions=dims_out,
        measures=measures_out, hierarchies=hier_out,
        default_schema=default_schema, source_type=source_type,
        source_type_confident=source_type_confident,
    )


def _map_standalone_metrics(
    metrics: list[SmlMetric],
    calculations: list[SmlCalculation],
    dataset_map: dict[str, SmlDataset],
    gen, warnings: list[ImportWarningResponse],
    default_schema: str = "",
    source_type: str = "postgresql",
    source_type_confident: bool = False,
) -> dict[str, Any]:
    """Fallback: if no model file exists, create a single model from metrics."""
    model_id = gen()
    source_id = gen()

    tables = _ModelTables(model_id, source_id, gen, dataset_map)
    for ds_name in _identify_fact_datasets([], metrics):
        tables.add(ds_name, "fact", "metric", warnings)

    measures_out = []
    for metric in metrics:
        row = _metric_measure(metric, None, tables, model_id, gen, warnings)
        if row is not None:
            measures_out.append(row)
    for calc in calculations:
        warnings.append(make_import_warning(
            code="atscale.calculation_manual",
            params={"metric": calc.unique_name},
            detail=(
                f"Calculated metric '{calc.unique_name}' uses MDX — manual "
                "setup needed"
            ),
        ))
    return _snapshot(
        model_id, source_id, gen,
        slug="atscale_model", display_name="AtScale Model",
        tables=tables, joins=[], dimensions=[], measures=measures_out,
        hierarchies=[], default_schema=default_schema, source_type=source_type,
        source_type_confident=source_type_confident,
    )


def _snapshot(
    model_id: str, source_id: str, gen, *, slug: str, display_name: str,
    tables: "_ModelTables", joins: list, dimensions: list, measures: list,
    hierarchies: list, default_schema: str, source_type: str,
    source_type_confident: bool,
) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "model_id": model_id,
        "model": {
            "id": model_id,
            "slug": slug,
            "display_name": display_name,
            "description": None,
            "refresh_strategy": "manual",
            "max_aggregates": 20,
            "aggregations_enabled": True,
            "include_all_measures": DEFAULT_INCLUDE_ALL_MEASURES,
        },
        "tables": tables.tables,
        "columns": tables.columns,
        "joins": joins,
        "dimensions": dimensions,
        "measures": measures,
        "hierarchies": hierarchies,
        "personas": [{
            "id": gen(),
            "model_id": model_id,
            "slug": "everyone",
            "name": "Everyone",
            "description": "Default persona — full access",
        }],
        "user_defined_attributes": tables.attributes,
        "uda_column_refs": [],
        "aggregates": [],
        "data_sources": [{
            "id": source_id,
            "model_id": model_id,
            "source_type": source_type,
            "display_name": "AtScale Import Source",
            "default_schema": default_schema or None,
            # Bug-5939: only mark the source as an unconfigured placeholder
            # (same convention as dbt_import.py/cube_import.py) when the
            # connector type could NOT be determined from the SML bundle —
            # a confidently-detected type is a real, usable value.
            "config": (
                {} if source_type_confident
                else {"unconfigured": True, "import_placeholder": True}
            ),
        }],
        "data_targets": [],
    }


def _metric_measure(
    metric: SmlMetric,
    model_folder: str | None,
    tables: "_ModelTables",
    model_id: str,
    gen,
    warnings: list[ImportWarningResponse],
) -> dict[str, Any] | None:
    """One measure row for an AtScale metric, or None when it is skipped."""
    calculation = _resolve_calc_method(
        metric.calculation_method, metric.unique_name, warnings,
    )
    if calculation is None:
        return None
    agg, invalid_reason = calculation
    row: dict[str, Any] = {
        "id": gen(),
        "model_id": model_id,
        "name": metric.unique_name,
        "display_name": metric.label or metric.unique_name,
        "description": metric.description or None,
        # The folder the model lists the metric in, else the metric's own.
        "display_folder": model_folder or (metric.folder or "").strip() or None,
        "measure_type": "standard",
        "default_agg": agg,
        "format": _format_token(metric.format, metric.unique_name, warnings),
        "semi_additive_behavior": _resolve_semi_additive(
            metric.semi_additive, metric.unique_name, warnings,
        ),
    }
    source_id, source_kind = tables.source(metric.dataset, metric.column)
    attribute = tables.attribute(source_id)
    if source_id is None:
        warnings.append(make_import_warning(
            code="atscale.metric_column_unresolved",
            params={"metric": metric.unique_name, "dataset": metric.dataset,
                    "column": metric.column},
            detail=(
                f"Metric '{metric.unique_name}' reads column '{metric.column}' "
                f"of dataset '{metric.dataset}', which was not imported; the "
                "measure has no source column until one is chosen."
            ),
        ))
    elif attribute is not None and (reason := measure_attribute_type_error(
        agg, attribute["name"], attribute["output_data_type"],
    )):
        # The import refuses a sum or average over a non-numeric attribute,
        # so the metric is kept disabled and unbound rather than refused.
        source_id = None
        invalid_reason = invalid_reason or (
            f"AtScale metric '{metric.unique_name}': {reason} Imported as a "
            "disabled measure."
        )
        warnings.append(make_import_warning(
            code="atscale.metric_type_mismatch",
            params={"metric": metric.unique_name, "column": metric.column},
            detail=invalid_reason,
        ))
    row["source_column_id"] = source_id if source_kind == "physical_column" else None
    row["user_defined_attribute_id"] = (
        source_id if source_kind == "user_defined_attribute" else None
    )
    row["is_invalid"] = invalid_reason is not None
    row["invalid_reason"] = invalid_reason
    if metric.is_hidden:
        warnings.append(make_import_warning(
            code="atscale.hidden_metric_visible",
            params={"metric": metric.unique_name},
            detail=(
                f"Metric '{metric.unique_name}' is hidden in AtScale and was "
                "imported visible. Hide its column or leave it out of persona "
                "allow-lists."
            ),
        ))
    return row


def _dimension_folder(dim: SmlDimension, warnings: list[ImportWarningResponse]) -> str | None:
    """The one display folder the dimension's hierarchies declare."""
    folders = sorted({h.folder for h in dim.hierarchies if h.folder})
    if len(folders) > 1:
        warnings.append(make_import_warning(
            code="atscale.folders_conflict",
            params={"dimension": dim.unique_name, "folders": folders},
            detail=(
                f"Dimension '{dim.unique_name}' has hierarchies in different "
                f"folders ({', '.join(folders)}); no display folder was set."
            ),
        ))
        return None
    return folders[0] if folders else None


def _resolve_calc_method(
    method: str | None,
    metric_name: str,
    warnings: list[ImportWarningResponse],
) -> tuple[str, str | None] | None:
    """Resolve an AtScale calculation_method to a Tessallite agg.

    Returns ``(default_agg, invalid_reason)``. ``invalid_reason`` is non-None
    when the method cannot be represented (statistical aggregations, or any
    unknown method): the measure is then imported as invalid/disabled with a
    warning rather than silently mapped to SUM (F-020-08). A distinct sum is
    omitted entirely so structural revalidation cannot re-enable it as a sum.
    """
    raw = (method or "").lower().strip()
    if raw == "sum distinct":
        warnings.append(make_import_warning(
            code="atscale.sum_distinct_skipped",
            params={"metric": metric_name},
            detail=(
                f"Metric '{metric_name}' was skipped because AtScale's distinct sum "
                "cannot be imported. Recreate the metric with distinct-sum semantics."
            ),
        ))
        return None
    if raw in _UNREPRESENTABLE_METHODS:
        reason = (
            f"AtScale metric '{metric_name}' uses '{method}', which "
            f"Tessallite cannot compute — imported as a disabled measure. "
            f"Recreate it as a calculated measure if needed."
        )
        warnings.append(make_import_warning(
            code="atscale.metric_disabled",
            params={"metric": metric_name, "reason": raw},
            detail=reason,
        ))
        return "sum", reason
    if raw in _CALC_METHOD_MAP:
        return _CALC_METHOD_MAP[raw], None
    reason = (
        f"Unsupported calculation_method '{method}' for metric "
        f"'{metric_name}' — imported as a disabled measure (defaulted to "
        f"'sum'). Remove and recreate this measure with a supported definition."
    )
    warnings.append(make_import_warning(
        code="atscale.metric_disabled",
        params={"metric": metric_name, "reason": raw or "unknown"},
        detail=reason,
    ))
    return "sum", reason


def _resolve_semi_additive(
    semi_additive: Any,
    metric_name: str,
    warnings: list[ImportWarningResponse],
) -> str | None:
    """Map an AtScale semi-additive position to a valid Tessallite enum.

    F-020-09: the previous code emitted f"{position}_value" (e.g.
    "last_value"), an invalid ``semi_additive_behavior`` enum that the
    rewriter could not interpret. Unknown positions warn and import as null.
    """
    if not semi_additive:
        return None
    position = (getattr(semi_additive, "position", "") or "").lower().strip()
    mapped = _SEMI_ADDITIVE_POSITION_MAP.get(position)
    if mapped is None:
        warnings.append(make_import_warning(
            code="atscale.semi_additive_omitted",
            params={"metric": metric_name, "position": position or "unknown"},
            detail=(
                f"Semi-additive position '{position}' on metric "
                f"'{metric_name}' has no Tessallite equivalent — imported as "
                "fully additive. Set the semi-additive behaviour manually."
            ),
        ))
        return None
    return mapped


def _identify_fact_datasets(
    relationships: list[SmlRelationship],
    metrics: list[SmlMetric] | None = None,
) -> list[str]:
    """Extract unique dataset names from relationships and metric bindings."""
    seen: set[str] = set()
    result: list[str] = []
    for rel in relationships:
        if rel.from_dataset and rel.from_dataset not in seen:
            seen.add(rel.from_dataset)
            result.append(rel.from_dataset)
    for metric in (metrics or []):
        if metric.dataset and metric.dataset not in seen:
            seen.add(metric.dataset)
            result.append(metric.dataset)
    return result


def _get_all_dimensions(
    relationships: list[SmlRelationship],
    dimension_refs: list[str] | None = None,
) -> list[str]:
    """Extract unique dimension names from relationships and model dimension_refs.

    Degenerate dimensions (e.g. transaction detail attributes) appear in the
    model's dimension_refs but have no relationship entry.  Including them
    ensures their datasets/columns are imported so hierarchy levels resolve.
    """
    seen: set[str] = set()
    result: list[str] = []
    for rel in relationships:
        if rel.to_dimension and rel.to_dimension not in seen:
            seen.add(rel.to_dimension)
            result.append(rel.to_dimension)
    for ref in (dimension_refs or []):
        if ref and ref not in seen:
            seen.add(ref)
            result.append(ref)
    return result


class _ModelTables:
    """The tables, physical columns and calculated columns of one imported model.

    A dataset defined by SQL has no Tessallite table form and is reported, not
    imported under its name. A calculated column (``sql``) becomes a computed
    attribute on its table, imported unvalidated; it is never bound as a
    physical column.
    """

    def __init__(self, model_id, source_id, gen, dataset_map):
        self.model_id = model_id
        self.source_id = source_id
        self.gen = gen
        self.dataset_map = dataset_map
        self.tables: list[dict[str, Any]] = []
        self.columns: list[dict[str, Any]] = []
        self.attributes: list[dict[str, Any]] = []
        self.table_ids: dict[str, str] = {}
        self._ids: dict[tuple[str, str], str] = {}
        self._attributes_by_id: dict[str, dict[str, Any]] = {}
        self._reported: set[str] = set()

    def add(
        self, ds_name: str, table_type: str, usage: str,
        warnings: list[ImportWarningResponse],
    ) -> None:
        if not ds_name or ds_name in self.table_ids or ds_name in self._reported:
            return
        ds = self.dataset_map.get(ds_name)
        if ds is None:
            self._reported.add(ds_name)
            warnings.append(make_import_warning(
                code="atscale.dataset_missing",
                params={"dataset": ds_name, "usage": usage},
                detail=f"Dataset '{ds_name}' referenced but not found",
            ))
            return
        if ds.sql:
            self._reported.add(ds_name)
            warnings.append(make_import_warning(
                code="atscale.sql_dataset_skipped",
                params={"dataset": ds_name},
                detail=(
                    f"Dataset '{ds_name}' is defined by SQL, which cannot be "
                    "imported; the fields and joins that read it have no source."
                ),
            ))
            return
        table_id = self.gen()
        self.table_ids[ds_name] = table_id
        physical = ds.table or ds.unique_name
        self.tables.append({
            "id": table_id,
            "model_id": self.model_id,
            "source_id": self.source_id,
            "physical_name": physical,
            "alias": physical,
            "display_name": ds.label or physical,
            "description": ds.description or None,
            "table_type": table_type,
        })
        for col in ds.columns:
            row_id = self.gen()
            self._ids[(ds_name, col.name)] = row_id
            if col.sql:
                attribute = {
                    "id": row_id,
                    "table_id": table_id,
                    "name": col.name,
                    "expression": col.sql,
                    "output_data_type": attribute_output_type(col.data_type),
                    "description": f"AtScale calculated column of dataset '{ds_name}'",
                    "validated": False,
                    "validation_error": None,
                }
                self.attributes.append(attribute)
                self._attributes_by_id[row_id] = attribute
                warnings.append(make_import_warning(
                    code="atscale.calculated_column_unvalidated",
                    params={"dataset": ds_name, "column": col.name},
                    detail=(
                        f"Calculated column '{col.name}' of dataset '{ds_name}' "
                        f"({col.sql}) was imported as an unvalidated computed "
                        "attribute."
                    ),
                ))
                continue
            self.columns.append({
                "id": row_id,
                "model_table_id": table_id,
                "column_name": col.name,
                "data_type": _normalize_data_type(col.data_type),
            })

    def source(self, ds_name: str, column: str) -> tuple[str | None, str]:
        """The id of a dataset column and whether it is physical or computed."""
        row_id = self._ids.get((ds_name, column))
        if row_id in self._attributes_by_id:
            return row_id, "user_defined_attribute"
        return row_id, "physical_column"

    def physical(self, ds_name: str, column: str) -> str | None:
        """A physical column id only: a join cannot read a computed attribute."""
        row_id, kind = self.source(ds_name, column)
        return row_id if kind == "physical_column" else None

    def attribute(self, row_id: str | None) -> dict[str, Any] | None:
        return self._attributes_by_id.get(row_id) if row_id else None

    def bind(self, field: dict[str, Any], ds_name: str, column: str) -> None:
        """Bind a dimension to a dataset column, physical or computed."""
        row_id, kind = self.source(ds_name, column) if column else (None, "physical_column")
        field["source_column_id"] = row_id if kind == "physical_column" else None
        if kind == "user_defined_attribute":
            field["user_defined_attribute_id"] = row_id


def _normalize_data_type(dt: str) -> str:
    dt_lower = dt.lower().strip()
    if "decimal" in dt_lower or "numeric" in dt_lower or "float" in dt_lower or "double" in dt_lower:
        return "numeric"
    if "int" in dt_lower or "long" in dt_lower:
        return "integer"
    if "date" in dt_lower or "time" in dt_lower:
        return "timestamp"
    if "bool" in dt_lower:
        return "boolean"
    return "string"


def _slugify(name: str) -> str:
    # Bug-7622: delegate to the shared BI-safe generator so digit-leading and
    # symbol-only names produce a valid slug instead of one that later trips
    # validate_bi_safe_slug and raises an uncaught 500 in the import endpoint.
    return slugify(name, fallback="atscale_model", separator="_")


def _id_gen():
    def _next() -> str:
        return str(uuid.uuid4())
    return _next
