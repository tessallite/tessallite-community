"""Map parsed dbt semantic models to Tessallite project bundle format.

Converts DbtParseResult into the same JSON structure that
parse_model_yaml / parse_project_yaml produce, so the existing
project_rehydrator can consume it directly.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from shared.connector_qualify import safe_ident
from shared.importers.dbt_parser import (
    DbtDimension,
    DbtMeasure,
    DbtMetric,
    DbtParseResult,
    DbtSavedQuery,
    DbtSemanticModel,
)
from shared.importers.filtered_measures import add_filtered_measure, measure_name_taken
from shared.importers.import_warnings import (
    ImportWarningResponse,
    extend_known_import_warnings,
    make_import_warning,
)
from shared.importers.physical_columns import physical_column_row
from shared.model_snapshot.slug_utils import slugify
from shared.model_defaults import DEFAULT_INCLUDE_ALL_MEASURES


_AGG_MAP: dict[str, str] = {
    "sum": "sum",
    "count": "count",
    "count_distinct": "count_distinct",
    # Bug-6591: emit CANONICAL default_agg tokens (VALID_DEFAULT_AGGS:
    # sum/avg/min/max/count/count_distinct + pNN). "average"/"median"/
    # "percentile" saved cleanly but failed LATE at query time (no such SQL
    # function). median == exact 50th percentile → p50. A bare "percentile"
    # has no fraction here so it is intentionally absent — _map_measures then
    # imports it as a disabled measure rather than guessing a percentile.
    "average": "avg",
    "avg": "avg",
    "min": "min",
    "max": "max",
    "median": "p50",
}

# F-020-08: dbt sum_boolean counts only rows where the boolean is TRUE; the
# previous map collapsed it to "count", which counts ALL rows (e.g. flags
# true/false/true → expected 2, count → 3). Tessallite has no boolean-sum
# aggregation, so it is imported as a disabled measure with a warning rather
# than a silently wrong number.
_UNREPRESENTABLE_AGGS: dict[str, str] = {
    "sum_boolean": (
        "dbt measure '%s' uses sum_boolean (count of true rows) — Tessallite "
        "has no equivalent aggregation. Imported as a disabled measure; "
        "recreate it as a calculated measure (e.g. COUNT with a filter)."
    ),
}

# dbt non_additive_dimension agg → valid Tessallite semi_additive_behavior
# enum (F-020-09). The previous code wrote f"{nad_agg}_over_{nad_name}" (e.g.
# "max_over_order_date"), an invalid enum the rewriter could not interpret.
_NAD_AGG_TO_SEMI_ADDITIVE: dict[str, str] = {
    "last": "last_non_empty",
    "first": "first_non_empty",
    "min": "min",
    "max": "max",
    "average": "avg_of_children",
    "avg": "avg_of_children",
}

_DIM_TYPE_MAP: dict[str, str] = {
    "categorical": "string",
    "time": "timestamp",
}

_SIMPLE_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


@dataclass
class MapResult:
    bundle: dict[str, Any]
    warnings: list[ImportWarningResponse] = field(default_factory=list)


def _resolve_field(field: DbtDimension | DbtMeasure) -> tuple[str, bool]:
    """Return the source text and whether it names a physical column."""
    if field.expr is None or field.expr == "":
        return field.name, True
    if isinstance(field.expr, str) and _SIMPLE_IDENT_RE.fullmatch(field.expr):
        return field.expr, True
    return str(field.expr), False


def _field_sql(field: DbtDimension | DbtMeasure) -> str:
    value, physical = _resolve_field(field)
    return safe_ident(value) if physical else f"({value})"


def map_dbt_to_tessallite(
    parsed: DbtParseResult,
    project_name: str = "dbt-import",
    project_display_name: str = "dbt Import",
) -> MapResult:
    warnings: list[ImportWarningResponse] = []
    extend_known_import_warnings(warnings, parsed.warnings)

    models: list[dict[str, Any]] = []
    homes: dict[str, tuple[DbtSemanticModel, dict[str, Any]]] = {}
    for sm in parsed.semantic_models:
        snap, sm_warnings = _map_semantic_model(sm)
        models.append(snap)
        extend_known_import_warnings(warnings, sm_warnings)
        for measure in sm.measures:
            homes[measure.name] = (sm, snap)

    _apply_metrics(parsed.metrics, homes, warnings)

    if parsed.saved_queries:
        _apply_saved_queries(parsed.saved_queries, models, warnings)

    bundle: dict[str, Any] = {
        "schema_version": 1,
        "export_format": "tessallite-project/v1",
        "project": {
            "slug": _slugify(project_name),
            "display_name": project_display_name,
        },
        "connections": [],
        "models": models,
    }

    return MapResult(bundle=bundle, warnings=warnings)


def _map_semantic_model(
    sm: DbtSemanticModel,
) -> tuple[dict[str, Any], list[ImportWarningResponse]]:
    warnings: list[ImportWarningResponse] = []
    gen = _id_gen()

    model_id = gen()
    source_id = gen()
    table_ref = _extract_model_ref(sm.model)
    table_name = table_ref.split(".")[-1] if "." in table_ref else table_ref

    table_id = gen()
    tables = [{
        "id": table_id,
        "model_id": model_id,
        "source_id": source_id,
        "physical_name": table_ref,
        "alias": table_name,
        "display_name": table_name,
        "description": sm.description,
        "table_type": "fact",
    }]

    columns: list[dict[str, Any]] = []
    # One row per physical column (model_columns is unique per table and
    # column name): a dimension and a measure on the same column share it.
    column_ids: dict[str, str] = {}
    dim_columns: dict[str, str] = {}
    measure_columns: dict[str, str] = {}
    expr_uda_map: dict[str, str] = {}
    udas_out: list[dict[str, Any]] = []
    uda_refs_out: list[dict[str, Any]] = []

    def _column(name: str, data_type: str) -> str:
        if name not in column_ids:
            row = physical_column_row(table_id, name, data_type)
            columns.append(row)
            column_ids[name] = row["id"]
        return column_ids[name]

    for dim in sm.dimensions:
        col_name, physical = _resolve_field(dim)
        if physical:
            dim_columns[dim.name] = _column(col_name, _DIM_TYPE_MAP.get(dim.dim_type, "string"))
        else:
            uda_id = gen()
            expr_uda_map[dim.name] = uda_id
            udas_out.append({
                "id": uda_id,
                "table_id": table_id,
                "name": f"dbt_{dim.name}",
                "expression": col_name,
                "output_data_type": _DIM_TYPE_MAP.get(dim.dim_type, "string"),
                "description": f"dbt expr for dimension '{dim.name}'",
                "validated": False,
                "validation_error": None,
            })
            warnings.append(make_import_warning(
                code="dbt.expression_unvalidated",
                params={"element_type": "dimension", "element_name": dim.name},
                detail=(
                    f"Dimension '{dim.name}' has SQL expression "
                    f"'{col_name}' — imported as unvalidated UDA"
                ),
            ))

    for measure in sm.measures:
        col_name, physical = _resolve_field(measure)
        if physical:
            measure_columns[measure.name] = _column(col_name, "numeric")
        else:
            uda_id = gen()
            expr_uda_map[measure.name] = uda_id
            udas_out.append({
                "id": uda_id,
                "table_id": table_id,
                "name": f"dbt_{measure.name}",
                "expression": col_name,
                "output_data_type": "numeric",
                "description": f"dbt expr for measure '{measure.name}'",
                "validated": False,
                "validation_error": None,
            })
            warnings.append(make_import_warning(
                code="dbt.expression_unvalidated",
                params={"element_type": "measure", "element_name": measure.name},
                detail=(
                    f"Measure '{measure.name}' has SQL expression "
                    f"'{col_name}' — imported as unvalidated UDA"
                ),
            ))

    dims_out: list[dict[str, Any]] = []
    for dim in sm.dimensions:
        is_time = dim.dim_type == "time"
        dim_entry: dict[str, Any] = {
            "id": gen(),
            "model_id": model_id,
            "name": dim.name,
            "display_name": dim.label or _humanize(dim.name),
            "description": dim.description or None,
            "is_time_dim": is_time,
        }
        if dim.name in expr_uda_map:
            dim_entry["user_defined_attribute_id"] = expr_uda_map[dim.name]
            dim_entry["source_column_id"] = None
        else:
            dim_entry["source_column_id"] = dim_columns.get(dim.name)
        dims_out.append(dim_entry)

    measures_out: list[dict[str, Any]] = []
    for m in sm.measures:
        raw_agg = (m.agg or "").lower().strip()
        invalid_reason: str | None = None
        if raw_agg in _UNREPRESENTABLE_AGGS:
            invalid_reason = _UNREPRESENTABLE_AGGS[raw_agg] % m.name
            warnings.append(make_import_warning(
                code="dbt.measure_disabled",
                params={"measure": m.name, "reason": raw_agg},
                detail=invalid_reason,
            ))
            agg = "sum"
        else:
            agg = _AGG_MAP.get(raw_agg)
            if agg is None:
                invalid_reason = (
                    f"Unsupported aggregation '{m.agg}' for measure '{m.name}' "
                    f"in model '{sm.name}' — imported as a disabled measure "
                    f"(defaulted to 'sum')."
                )
                warnings.append(make_import_warning(
                    code="dbt.measure_disabled",
                    params={"measure": m.name, "reason": raw_agg or "unknown"},
                    detail=invalid_reason,
                ))
                agg = "sum"

        semi_additive = None
        if m.non_additive_dimension:
            nad_name = m.non_additive_dimension.get("name", "")
            nad_agg = (m.non_additive_dimension.get("agg", "") or "").lower().strip()
            if nad_name and nad_agg:
                semi_additive = _NAD_AGG_TO_SEMI_ADDITIVE.get(nad_agg)
                if semi_additive is None:
                    warnings.append(make_import_warning(
                        code="dbt.semi_additive_omitted",
                        params={"measure": m.name, "behavior": nad_agg},
                        detail=(
                            f"Non-additive dimension agg '{nad_agg}' on measure "
                            f"'{m.name}' has no Tessallite semi-additive equivalent "
                            "— imported as fully additive. Set it manually."
                        ),
                    ))

        measure_entry: dict[str, Any] = {
            "id": gen(),
            "model_id": model_id,
            "name": m.name,
            "display_name": m.label or _humanize(m.name),
            "description": m.description or None,
            "measure_type": "standard",
            "default_agg": agg,
            "is_invalid": invalid_reason is not None,
            "invalid_reason": invalid_reason,
            "semi_additive_behavior": semi_additive,
        }
        if m.name in expr_uda_map:
            measure_entry["user_defined_attribute_id"] = expr_uda_map[m.name]
            measure_entry["source_column_id"] = None
        else:
            measure_entry["source_column_id"] = measure_columns.get(m.name)
        measures_out.append(measure_entry)

    joins_out: list[dict[str, Any]] = []
    for entity in sm.entities:
        if entity.entity_type == "foreign":
            warnings.append(make_import_warning(
                code="dbt.join_manual",
                params={"entity": entity.name, "model": sm.name},
                detail=(
                    f"Foreign entity '{entity.name}' in model '{sm.name}' "
                    "detected — join will need manual configuration in Tessallite"
                ),
            ))

    hier_out: list[dict[str, Any]] = []
    time_dims = [d for d in sm.dimensions if d.dim_type == "time"]
    for td in time_dims:
        grain = td.type_params.get("time_granularity", "day")
        levels = _time_levels_for_grain(grain)
        if grain.lower() == "week":
            warnings.append(make_import_warning(
                code="dbt.week_level_omitted",
                params={"dimension": td.name, "model": sm.name},
                detail=(
                    f"Time dimension '{td.name}' in model '{sm.name}' is weekly in dbt; "
                    "its hierarchy stops at month because the standard calendar does not number weeks"
                ),
            ))
        h_id = gen()
        time_col_id = dim_columns.get(td.name)
        extract_source = _field_sql(td)
        level_entries = []
        for i, lvl in enumerate(levels):
            uda_id = gen()
            uda_name = f"{td.name}_{lvl.lower()}"
            udas_out.append({
                "id": uda_id,
                "table_id": table_id,
                "name": uda_name,
                "expression": f"EXTRACT({lvl.upper()} FROM ({extract_source}))",
                "output_data_type": "integer",
                "description": f"Auto-generated for hierarchy '{td.name}_hierarchy' ({lvl.lower()})",
                "validated": False,
                "validation_error": None,
            })
            if time_col_id:
                uda_refs_out.append({
                    "id": gen(),
                    "attribute_id": uda_id,
                    "column_id": time_col_id,
                })
            level_entries.append({
                "id": gen(),
                "hierarchy_id": h_id,
                "name": lvl,
                "ordinal": i,
                "key_attribute_id": uda_id,
                "key_attribute_source": "user_defined_attribute",
                "time_unit": lvl.lower(),
            })
        hier_out.append({
            "id": h_id,
            "model_id": model_id,
            "name": f"{td.name}_hierarchy",
            "type": "date_embedded",
            "dimension_kind": "time",
            "calendar_type": "standard",
            "levels": level_entries,
        })

    snapshot: dict[str, Any] = {
        "schema_version": 2,
        "model_id": model_id,
        "model": {
            "id": model_id,
            "slug": _slugify(sm.name),
            "display_name": sm.label or _humanize(sm.name),
            "description": sm.description or None,
            "refresh_strategy": "manual",
            "max_aggregates": 20,
            "aggregations_enabled": True,
            "include_all_measures": DEFAULT_INCLUDE_ALL_MEASURES,
        },
        "tables": tables,
        "columns": columns,
        "joins": joins_out,
        "dimensions": dims_out,
        "measures": measures_out,
        "hierarchies": hier_out,
        "personas": [{
            "id": gen(),
            "model_id": model_id,
            "slug": "everyone",
            "name": "Everyone",
            "description": "Default persona — full access",
        }],
        "user_defined_attributes": udas_out,
        "uda_column_refs": uda_refs_out,
        "aggregates": [],
        "data_sources": [{
            "id": source_id,
            "model_id": model_id,
            "source_type": "import_placeholder",
            "display_name": "dbt Import Source",
            "config": {},
        }],
        "data_targets": [],
    }
    return snapshot, warnings


def _apply_metrics(
    metrics: list[DbtMetric],
    homes: dict[str, tuple[DbtSemanticModel, dict[str, Any]]],
    warnings: list[ImportWarningResponse],
) -> None:
    """Apply simple metrics; name every metric kind that needs manual setup."""
    for metric in metrics:
        if metric.metric_type == "simple":
            measure_ref = metric.type_params.get("measure", "")
            if isinstance(measure_ref, dict):
                measure_ref = measure_ref.get("name", "")
            home = homes.get(measure_ref) if isinstance(measure_ref, str) else None
            if home is None:
                warnings.append(make_import_warning(
                    code="dbt.metric_reference_missing",
                    params={"metric": metric.name, "reference": str(measure_ref)},
                    detail=(
                        f"Simple metric '{metric.name}' references unknown "
                        f"measure '{measure_ref}'"
                    ),
                ))
                continue
            filters = [f for f in (metric.filter, metric.measure_filter) if f]
            if filters:
                _add_filtered_metric(metric, measure_ref, filters, home, warnings)
                continue
            m = next(row for row in home[1]["measures"] if row["name"] == measure_ref)
            if metric.label:
                m["display_name"] = metric.label
            if metric.description:
                m["description"] = metric.description

        elif metric.metric_type == "derived":
            warnings.append(make_import_warning(
                code="dbt.metric_manual",
                params={"metric": metric.name, "metric_type": "derived"},
                detail=(
                    f"Derived metric '{metric.name}' imported as a note — "
                    "create a calculated measure manually if needed"
                ),
            ))

        elif metric.metric_type == "cumulative":
            warnings.append(make_import_warning(
                code="dbt.metric_manual",
                params={"metric": metric.name, "metric_type": "cumulative"},
                detail=(
                    f"Cumulative metric '{metric.name}' — Tessallite represents "
                    "time-variant measures differently; review after import"
                ),
            ))

        elif metric.metric_type in ("ratio", "conversion"):
            warnings.append(make_import_warning(
                code="dbt.metric_manual",
                params={"metric": metric.name, "metric_type": metric.metric_type},
                detail=(
                    f"{metric.metric_type.title()} metric '{metric.name}' "
                    "requires manual setup as a calculated measure"
                ),
            ))

        else:
            warnings.append(make_import_warning(
                code="dbt.metric_type_unknown",
                params={"metric": metric.name, "metric_type": metric.metric_type},
                detail=(
                    f"Unknown metric type '{metric.metric_type}' for '{metric.name}'"
                ),
            ))


def _add_filtered_metric(
    metric: DbtMetric,
    measure_name: str,
    filters: list[str],
    home: tuple[DbtSemanticModel, dict[str, Any]],
    warnings: list[ImportWarningResponse],
) -> None:
    """A filtered simple metric becomes its own measure over the filtered rows.

    A dbt metric filter is scoped to that one metric, so it never lands on a
    persona (persona filters scope every measure). It becomes a measure over a
    computed attribute carrying the condition (``shared.importers.filtered_measures``);
    the base measure is left as it is.
    """
    sm, snapshot = home
    base_row = next(row for row in snapshot["measures"] if row["name"] == measure_name)
    conditions = [_dbt_condition_sql(text, sm) for text in filters]
    reason = None
    if base_row["is_invalid"]:
        reason = "base_measure_disabled"
    elif measure_name_taken(snapshot, metric.name):
        reason = "name_in_use"
    elif any(condition is None for condition in conditions):
        reason = "unsupported_filter"
    else:
        base = next(m for m in sm.measures if m.name == measure_name)
        value = _field_sql(base)
        # A dbt categorical dimension can be text, numeric, or Boolean. It
        # supplies a source expression but does not declare its scalar type.
        try:
            add_filtered_measure(
                snapshot,
                table_id=snapshot["tables"][0]["id"],
                measure={
                    "name": metric.name,
                    "display_name": metric.label or _humanize(metric.name),
                    "description": metric.description or base_row.get("description"),
                    "default_agg": base_row["default_agg"],
                    "semi_additive_behavior": base_row.get("semi_additive_behavior"),
                },
                conditions=[c for c in conditions if c is not None],
                value=value,
                column_types={},
            )
        except ValueError as exc:
            reason = str(exc)
    if reason is not None:
        warnings.append(make_import_warning(
            code="dbt.metric_filter_skipped",
            params={"metric": metric.name, "reason": reason},
            detail=(
                f"Metric '{metric.name}' was not imported ({reason}); its filter "
                f"cannot be carried: {' AND '.join(filters)}. Recreate it as a "
                "measure over a computed attribute with the condition."
            ),
        ))
        return
    warnings.append(make_import_warning(
        code="dbt.metric_filter_imported",
        params={"metric": metric.name},
        detail=(
            f"Metric '{metric.name}' was imported as a measure over an "
            "unvalidated computed attribute that carries its filter. Configure "
            "the connection, sync the table's source columns and validate "
            "the attribute."
        ),
    ))


_DIMENSION_REF_RE = re.compile(r"\{\{\s*Dimension\(\s*['\"]([^'\"]+)['\"]\s*\)\s*\}\}")


def _dbt_condition_sql(text: str, sm: DbtSemanticModel) -> str | None:
    """Translate a metric filter into SQL over the semantic model's own table.

    ``{{ Dimension('entity__name') }}`` becomes the dimension's expression when
    the entity is one of this model's own (non-foreign) entities, or when the
    reference names no entity. Anything else (another model's dimension, a time
    dimension with a grain, an entity, any other template) cannot be carried
    and returns None.
    """
    local_entities = {e.name for e in sm.entities if e.entity_type != "foreign"}
    dimensions = {d.name: d for d in sm.dimensions}
    unresolved = False

    def _substitute(match: re.Match) -> str:
        nonlocal unresolved
        *path, name = match.group(1).split("__")
        dim = dimensions.get(name)
        if dim is None or len(path) > 1 or (path and path[0] not in local_entities):
            unresolved = True
            return match.group(0)
        return _field_sql(dim)

    sql = _DIMENSION_REF_RE.sub(_substitute, text).strip()
    if unresolved or not sql or any(token in sql for token in ("{{", "}}", "{%", "%}")):
        return None
    return sql


def _apply_saved_queries(
    saved_queries: list[DbtSavedQuery],
    models: list[dict[str, Any]],
    warnings: list[ImportWarningResponse],
) -> None:
    """Record saved_queries as informational notes on the bundle."""
    for sq in saved_queries:
        parts = [f"saved_query '{sq.name}'"]
        if sq.metrics:
            parts.append(f"metrics: {', '.join(sq.metrics[:5])}")
        if sq.group_by:
            dims = [g.replace("Dimension('", "").rstrip("')") for g in sq.group_by[:5]]
            parts.append(f"group_by: {', '.join(dims)}")
        if sq.where:
            parts.append(f"filters: {len(sq.where)}")
        warnings.append(make_import_warning(
            code="dbt.saved_query_manual",
            params={"saved_query": sq.name},
            detail=(
                f"{' | '.join(parts)} — "
                "create a Tessallite report template or saved view to replicate"
            ),
        ))


def _extract_model_ref(ref_str: str) -> str:
    match = re.match(r"ref\(['\"](\w+)['\"]\)", ref_str)
    if match:
        return match.group(1)
    return ref_str


def _slugify(name: str) -> str:
    # Bug-7622: delegate to the shared BI-safe generator so digit-leading and
    # symbol-only names produce a valid slug (fallback + leading-underscore +
    # 64-char bound) instead of a slug that later trips validate_bi_safe_slug
    # and raises an uncaught 500 in the import endpoint.
    return slugify(name, fallback="dbt_model", separator="_")


def _humanize(name: str) -> str:
    return name.replace("_", " ").replace("-", " ").title()


def _time_levels_for_grain(grain: str) -> list[str]:
    # The hierarchy uses the standard calendar, which does not number weeks, so
    # a weekly dbt grain stops at the month above it.
    all_levels = ["Year", "Quarter", "Month", "Day"]
    grain_idx = {
        "year": 0,
        "quarter": 1,
        "month": 2,
        "week": 2,
        "day": 3,
    }
    idx = grain_idx.get(grain.lower(), 3)
    return all_levels[: idx + 1]


def _id_gen():
    def _next() -> str:
        return str(uuid.uuid4())
    return _next
