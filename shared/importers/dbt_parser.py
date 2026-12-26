"""Parse dbt v1.7+ semantic model YAML into intermediate structures.

Handles dbt's ``semantic_models`` and ``metrics`` top-level keys.
Produces a list of parsed semantic models and metric definitions that
dbt_mapper.py then converts to Tessallite project bundles.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import yaml

from shared.importers.import_warnings import (
    ImportWarningResponse,
    extend_known_import_warnings,
    make_import_warning,
)

from shared.importers.yaml_structure import YamlStructureError, list_items, mapping_field, text_fields


@dataclass
class DbtEntity:
    name: str
    entity_type: str  # primary, foreign, unique, natural
    expr: str | None = None


@dataclass
class DbtDimension:
    name: str
    dim_type: str  # categorical, time
    expr: str | None = None
    type_params: dict[str, Any] = field(default_factory=dict)
    description: str = ""
    label: str = ""


@dataclass
class DbtMeasure:
    name: str
    agg: str  # sum, count, count_distinct, average, min, max, median, percentile
    expr: str | int | float | None = None
    description: str = ""
    label: str = ""
    create_metric: bool = False
    non_additive_dimension: dict[str, Any] | None = None
    agg_time_dimension: str | None = None


@dataclass
class DbtSemanticModel:
    name: str
    model: str  # ref('model_name') or table reference
    description: str = ""
    label: str = ""
    entities: list[DbtEntity] = field(default_factory=list)
    dimensions: list[DbtDimension] = field(default_factory=list)
    measures: list[DbtMeasure] = field(default_factory=list)
    defaults: dict[str, Any] = field(default_factory=dict)


@dataclass
class DbtMetric:
    name: str
    metric_type: str  # simple, derived, cumulative, ratio, conversion
    label: str = ""
    description: str = ""
    type_params: dict[str, Any] = field(default_factory=dict)
    filter: str | None = None
    measure_filter: str | None = None


@dataclass
class DbtSavedQuery:
    name: str
    description: str = ""
    label: str = ""
    metrics: list[str] = field(default_factory=list)
    group_by: list[str] = field(default_factory=list)
    where: list[str] = field(default_factory=list)
    exports: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class DbtParseResult:
    semantic_models: list[DbtSemanticModel] = field(default_factory=list)
    metrics: list[DbtMetric] = field(default_factory=list)
    saved_queries: list[DbtSavedQuery] = field(default_factory=list)
    warnings: list[ImportWarningResponse] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class DbtParseError(Exception):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__(f"{len(errors)} parse error(s): {'; '.join(errors[:5])}")


def parse_dbt_yaml(content: str, *, filename: str = "dbt YAML") -> DbtParseResult:
    try:
        doc = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise DbtParseError([f"{filename}: invalid YAML: {exc}"]) from exc
    if not isinstance(doc, dict):
        raise DbtParseError([f"{filename}: YAML root must be a mapping"])

    return _parse_document(doc, filename)


def _parse_document(doc: dict[str, Any], filename: str) -> DbtParseResult:
    result = DbtParseResult()
    try:
        for raw, path in list_items(doc, "semantic_models", filename):
            sm = _parse_semantic_model(raw, path, result)
            if sm:
                result.semantic_models.append(sm)
        for raw, path in list_items(doc, "metrics", filename):
            metric = _parse_metric(raw, path, result)
            if metric:
                result.metrics.append(metric)
        for raw, path in list_items(doc, "saved_queries", filename):
            sq = _parse_saved_query(raw, path, result)
            if sq:
                result.saved_queries.append(sq)
    except YamlStructureError as exc:
        raise DbtParseError([str(exc)]) from exc

    if not result.semantic_models and not result.metrics and not result.saved_queries:
        result.errors.append(
            "No semantic_models, metrics, or saved_queries found. "
            "Ensure the YAML uses dbt v1.7+ semantic layer format."
        )

    if result.errors:
        raise DbtParseError(result.errors)

    return result


def parse_dbt_project(files: dict[str, str]) -> DbtParseResult:
    combined = DbtParseResult()
    skipped_errors: list[str] = []

    for filename, content in sorted(files.items()):
        if not filename.endswith((".yml", ".yaml")):
            continue
        try:
            doc = yaml.safe_load(content)
        except yaml.YAMLError:
            skipped_errors.append(f"{filename}: invalid YAML")
            combined.warnings.append(make_import_warning(
                code="dbt.file_skipped",
                params={"file": filename, "reason": "invalid_yaml"},
                detail=f"Skipped {filename}: invalid YAML",
            ))
            continue

        if not isinstance(doc, dict):
            continue
        has_semantic = "semantic_models" in doc or "metrics" in doc or "saved_queries" in doc
        if not has_semantic:
            continue

        try:
            partial = _parse_document(doc, filename)
        except DbtParseError as exc:
            skipped_errors.extend(exc.errors)
            reason = "; ".join(exc.errors[:3])
            combined.warnings.append(make_import_warning(
                code="dbt.file_skipped",
                params={"file": filename, "reason": reason},
                detail=f"Skipped {filename}: {reason}",
            ))
            continue
        combined.semantic_models.extend(partial.semantic_models)
        combined.metrics.extend(partial.metrics)
        combined.saved_queries.extend(partial.saved_queries)
        extend_known_import_warnings(combined.warnings, partial.warnings)

    if not combined.semantic_models:
        combined.errors.append("No semantic_models found in any YAML file")
        raise DbtParseError(combined.errors + skipped_errors)

    return combined


def _parse_semantic_model(
    raw: dict[str, Any], path: str, result: DbtParseResult
) -> DbtSemanticModel | None:
    text_fields(raw, path, "name", "model", "label", "description")
    name = raw.get("name", "")
    if not name:
        result.errors.append(f"{path}: semantic_model entry missing 'name'")
        return None

    model_ref = raw.get("model", "")
    if not model_ref:
        result.errors.append(f"{path}: semantic_model '{name}' missing 'model'")
        return None

    sm = DbtSemanticModel(
        name=name,
        model=model_ref,
        description=raw.get("description", ""),
        label=raw.get("label", ""),
        defaults=mapping_field(raw, "defaults", path),
    )

    for e, item_path in list_items(raw, "entities", path):
        text_fields(e, item_path, "name", "type")
        sm.entities.append(DbtEntity(
            name=e.get("name", ""),
            entity_type=e.get("type", "primary"),
            expr=e.get("expr"),
        ))

    for d, item_path in list_items(raw, "dimensions", path):
        text_fields(d, item_path, "name", nullable=False)
        text_fields(d, item_path, "type", "expr", "label", "description")
        type_params = mapping_field(d, "type_params", item_path)
        text_fields(type_params, f"{item_path}.type_params", "time_granularity", nullable=False)
        sm.dimensions.append(DbtDimension(
            name=d.get("name", ""),
            dim_type=d.get("type", "categorical"),
            expr=d.get("expr"),
            type_params=type_params,
            description=d.get("description", ""),
            label=d.get("label", ""),
        ))

    for m, item_path in list_items(raw, "measures", path):
        text_fields(m, item_path, "name", nullable=False)
        text_fields(m, item_path, "agg", "label", "description", "agg_time_dimension")
        if m.get("expr") is not None and not isinstance(m["expr"], (str, int, float)):
            raise YamlStructureError(f"{item_path}.expr must be a scalar expression")
        nad = mapping_field(m, "non_additive_dimension", item_path, nullable=True)
        text_fields(nad, f"{item_path}.non_additive_dimension", "name", "agg")
        sm.measures.append(DbtMeasure(
            name=m.get("name", ""),
            agg=m.get("agg", "sum"),
            expr=m.get("expr"),
            description=m.get("description", ""),
            label=m.get("label", ""),
            create_metric=m.get("create_metric", False),
            non_additive_dimension=nad or None,
            agg_time_dimension=m.get("agg_time_dimension"),
        ))

    return sm


def _parse_metric(
    raw: dict[str, Any], path: str, result: DbtParseResult
) -> DbtMetric | None:
    text_fields(raw, path, "name", "type", "label", "description")
    name = raw.get("name", "")
    if not name:
        result.errors.append(f"{path}: metric entry missing 'name'")
        return None

    metric_type = raw.get("type", "")
    if not metric_type:
        result.errors.append(f"{path}: metric '{name}' missing 'type'")
        return None

    type_params = mapping_field(raw, "type_params", f"{path} ('{name}')")
    measure = type_params.get("measure") if metric_type == "simple" else None
    if "measure" in type_params and metric_type == "simple" and not isinstance(measure, (str, dict)):
        raise YamlStructureError(f"{path}.type_params.measure must be a mapping or text")
    if isinstance(measure, dict):
        text_fields(measure, f"{path}.type_params.measure", "name")
    measure_filter = measure.get("filter") if isinstance(measure, dict) else None
    try:
        filter_text = _filter_text(raw.get("filter"))
        measure_filter_text = _filter_text(measure_filter)
    except ValueError as exc:
        result.errors.append(f"{path}: metric '{name}': {exc}")
        return None

    return DbtMetric(
        name=name,
        metric_type=metric_type,
        label=raw.get("label", name),
        description=raw.get("description", ""),
        type_params=type_params,
        filter=filter_text,
        measure_filter=measure_filter_text,
    )


def _filter_text(raw_filter: Any) -> str | None:
    """One SQL-template condition from a dbt ``filter`` (text, list or mapping)."""
    if raw_filter is None or raw_filter == "":
        return None
    if isinstance(raw_filter, list):
        # Each listed filter keeps its own precedence ("a OR b" stays one term).
        return " AND ".join(f"({_filter_term(item)})" for item in raw_filter) or None
    return _filter_term(raw_filter)


def _filter_term(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("where_sql_template")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("filter must contain a non-empty SQL template")
    return value


def _parse_saved_query(
    raw: dict[str, Any], path: str, result: DbtParseResult
) -> DbtSavedQuery | None:
    text_fields(raw, path, "name", "label", "description")
    name = raw.get("name", "")
    if not name:
        result.warnings.append(make_import_warning(
            code="dbt.saved_query_skipped",
            params={"reason": "missing_name"},
            detail="saved_query entry missing 'name' — skipped",
        ))
        return None

    query_params = mapping_field(raw, "query_params", path)
    query_path = f"{path}.query_params"
    metrics = [item for item, _ in list_items(query_params, "metrics", query_path, (str,))]
    group_by = [item for item, _ in list_items(query_params, "group_by", query_path, (str,))]
    where_raw = query_params.get("where", [])
    where = []
    if where_raw is not None and where_raw != "":
        for index, term in enumerate(where_raw if isinstance(where_raw, list) else [where_raw]):
            try:
                where.append(_filter_term(term))
            except ValueError as exc:
                raise YamlStructureError(f"{query_path}.where[{index}]: {exc}") from exc

    exports = [item for item, _ in list_items(raw, "exports", path)]
    if exports:
        result.warnings.append(make_import_warning(
            code="dbt.saved_query_exports_omitted",
            params={"saved_query": name, "count": len(exports)},
            detail=(
                f"saved_query '{name}' has {len(exports)} export(s) — "
                "Tessallite does not import dbt export configs"
            ),
        ))

    return DbtSavedQuery(
        name=name,
        description=raw.get("description", ""),
        label=raw.get("label", ""),
        metrics=metrics,
        group_by=group_by,
        where=where,
        exports=exports,
    )
