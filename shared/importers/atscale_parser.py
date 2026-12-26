"""Parse AtScale SML (Semantic Modeling Language) projects into intermediate structures.

SML uses a multi-file YAML layout:
    catalog.yml (or atscale.yml)  — project root
    models/                       — one YAML per model (relationships + metric refs)
    dimensions/                   — dimension definitions with hierarchies + levels
    metrics/                      — simple metrics (calculation_method + column)
    calculations/                 — MDX/calculated metrics
    datasets/                     — table/column definitions
    connections/                  — connection configs (schema/database/platform captured;
                                     credentials are never present in an SML bundle)

Produces a list of parsed structures that atscale_mapper.py then converts to
Tessallite project bundles.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from shared.importers.import_warnings import (
    ImportWarningResponse,
    make_import_warning,
)

from shared.importers.yaml_structure import YamlStructureError, list_items, mapping_field, text_fields


@dataclass
class SmlColumn:
    name: str
    data_type: str = ""
    sql: str | None = None


@dataclass
class SmlDataset:
    unique_name: str
    label: str = ""
    table: str = ""
    sql: str | None = None
    connection_id: str = ""
    description: str = ""
    columns: list[SmlColumn] = field(default_factory=list)


@dataclass
class SmlLevel:
    unique_name: str
    label: str = ""
    dataset: str = ""
    name_column: str = ""
    key_columns: list[str] = field(default_factory=list)
    sort_column: str = ""
    time_unit: str = ""
    is_unique_key: bool = False


@dataclass
class SmlHierarchy:
    unique_name: str
    label: str = ""
    folder: str = ""
    levels: list[str] = field(default_factory=list)


@dataclass
class SmlDimension:
    unique_name: str
    label: str = ""
    description: str = ""
    dim_type: str = "standard"
    is_degenerate: bool = False
    hierarchies: list[SmlHierarchy] = field(default_factory=list)
    level_attributes: list[SmlLevel] = field(default_factory=list)


@dataclass
class SmlRelationship:
    unique_name: str = ""
    from_dataset: str = ""
    from_join_columns: list[str] = field(default_factory=list)
    to_dimension: str = ""
    to_level: str = ""
    role_play: str = ""


@dataclass
class SmlSemiAdditive:
    position: str = ""  # first, last, first_child, last_child


@dataclass
class SmlMetric:
    unique_name: str
    label: str = ""
    description: str = ""
    calculation_method: str = ""
    dataset: str = ""
    column: str = ""
    format: str = ""
    folder: str = ""
    is_hidden: bool = False
    semi_additive: SmlSemiAdditive | None = None
    unrelated_dimensions_handling: str = ""


@dataclass
class SmlCalculation:
    unique_name: str
    label: str = ""
    description: str = ""
    expression: str = ""
    format: str = ""
    is_hidden: bool = False
    mdx_aggregation_function: str = ""


@dataclass
class SmlRowSecurity:
    unique_name: str
    label: str = ""
    dimension: str = ""
    attribute: str = ""


@dataclass
class SmlConnection:
    unique_name: str
    label: str = ""
    schema: str = ""
    database: str = ""
    # Bug-5939 (F-020-03): AtScale's public SML spec does not settle on one
    # canonical key for the underlying database platform across connector
    # config blocks — capture whichever of these plausible keys is present
    # (see `_parse_connection` below) so the mapper can attempt to preserve
    # the real source type instead of always defaulting to postgresql.
    platform: str = ""


@dataclass
class SmlModel:
    unique_name: str
    label: str = ""
    description: str = ""
    relationships: list[SmlRelationship] = field(default_factory=list)
    metric_refs: list[str] = field(default_factory=list)
    # The display folder a model gives each metric it lists.
    metric_folders: dict[str, str] = field(default_factory=dict)
    dimension_refs: list[str] = field(default_factory=list)


@dataclass
class SmlCatalog:
    unique_name: str
    label: str = ""


@dataclass
class SmlParseResult:
    catalog: SmlCatalog | None = None
    models: list[SmlModel] = field(default_factory=list)
    dimensions: list[SmlDimension] = field(default_factory=list)
    datasets: list[SmlDataset] = field(default_factory=list)
    metrics: list[SmlMetric] = field(default_factory=list)
    calculations: list[SmlCalculation] = field(default_factory=list)
    connections: list[SmlConnection] = field(default_factory=list)
    row_security_rules: list[SmlRowSecurity] = field(default_factory=list)
    warnings: list[ImportWarningResponse] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class SmlParseError(Exception):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__(f"{len(errors)} parse error(s): {'; '.join(errors[:5])}")


def parse_sml_project(files: dict[str, str]) -> SmlParseResult:
    """Parse a dict of {relative_path: yaml_content} representing an SML project."""
    result = SmlParseResult()

    for filepath, content in sorted(files.items()):
        if not filepath.endswith((".yml", ".yaml")):
            continue
        # Skip combined/ convenience aggregation files that duplicate
        # objects already present in individual files.
        parts = filepath.replace("\\", "/").split("/")
        if "combined" in parts:
            continue
        try:
            docs = list(yaml.safe_load_all(content))
        except yaml.YAMLError:
            result.warnings.append(make_import_warning(
                code="atscale.file_skipped",
                params={"file": filepath, "reason": "invalid_yaml"},
                detail=f"Skipped {filepath}: invalid YAML",
            ))
            continue

        for index, doc in enumerate(docs, start=1):
            if not isinstance(doc, dict):
                continue

            path = f"{filepath} (document {index})"
            try:
                text_fields(doc, path, "object_type")
                obj_type = doc.get("object_type")
                if not obj_type:
                    if "unique_name" not in doc or not filepath.endswith(("atscale.yml", "catalog.yml")):
                        continue
                    obj_type = "catalog"
                text_fields(doc, path, "unique_name", "label", "description")
                _dispatch_object(doc, obj_type, filepath, path, result)
            except YamlStructureError as exc:
                result.errors.append(str(exc))

    # Deduplicate models by unique_name — LLM-generated SML files sometimes
    # contain repeated model documents (multi-doc YAML or duplicate files).
    if len(result.models) > 1:
        seen: dict[str, int] = {}
        deduped: list[SmlModel] = []
        for m in result.models:
            if m.unique_name in seen:
                result.warnings.append(make_import_warning(
                    code="atscale.duplicate_model_ignored",
                    params={"model": m.unique_name},
                    detail=(
                        f"Duplicate model '{m.unique_name}' — keeping first "
                        "occurrence"
                    ),
                ))
            else:
                seen[m.unique_name] = len(deduped)
                deduped.append(m)
        result.models = deduped

    if not result.models and not result.metrics:
        result.errors.append("No models or metrics found in SML project")
        raise SmlParseError(result.errors)

    if result.errors:
        raise SmlParseError(result.errors)

    return result


def parse_sml_directory(root: Path) -> SmlParseResult:
    """Parse an SML project from a filesystem directory."""
    files: dict[str, str] = {}
    for f in root.rglob("*.yml"):
        rel = str(f.relative_to(root)).replace("\\", "/")
        files[rel] = f.read_text(encoding="utf-8")
    for f in root.rglob("*.yaml"):
        rel = str(f.relative_to(root)).replace("\\", "/")
        if rel not in files:
            files[rel] = f.read_text(encoding="utf-8")
    return parse_sml_project(files)


def _dispatch_object(
    doc: dict[str, Any], obj_type: str, filepath: str, path: str, result: SmlParseResult
) -> None:
    if obj_type == "catalog":
        result.catalog = SmlCatalog(
            unique_name=doc.get("unique_name", ""),
            label=doc.get("label", ""),
        )
    elif obj_type == "model":
        _parse_model(doc, path, result)
    elif obj_type == "dimension":
        _parse_dimension(doc, path, result)
    elif obj_type == "dataset":
        _parse_dataset(doc, path, result)
    elif obj_type == "metric":
        _parse_metric(doc, path, result)
    elif obj_type == "metric_calc":
        _parse_calculation(doc, path, result)
    elif obj_type == "connection":
        result.connections.append(SmlConnection(
            unique_name=doc.get("unique_name", ""),
            label=doc.get("label", ""),
            schema=doc.get("schema", ""),
            database=doc.get("database", ""),
            # Bug-5939: `as_connection` is the confirmed real-world AtScale
            # SML key for the platform/connection-pool name — see the
            # shipped example fixture
            # docs/strategy/competitive-analysis/atscale/sml-models-crisp-cpg-retail/connections/Connection - Crisp.yml,
            # which has ``as_connection: Databricks``. Other spellings are
            # kept as fallbacks for connector/version variance; the
            # mapper's keyword heuristic (matching unique_name/label text)
            # is the last resort when none of these are present.
            platform=str(
                doc.get("as_connection")
                or doc.get("platform")
                or doc.get("type")
                or doc.get("adapter")
                or doc.get("database_platform")
                or doc.get("connection_type")
                or ""
            ),
        ))
    elif obj_type == "row_security":
        _parse_row_security(doc, path, result)
    elif obj_type in ("composite_model", "package"):
        result.warnings.append(make_import_warning(
            code="atscale.object_type_unsupported",
            params={"object_type": obj_type, "file": filepath},
            detail=(
                f"Object type '{obj_type}' in {filepath} is not imported — "
                "review manually after import"
            ),
        ))
    else:
        result.warnings.append(make_import_warning(
            code="atscale.object_type_unknown",
            params={"object_type": str(obj_type), "file": filepath},
            detail=f"Unknown object_type '{obj_type}' in {filepath}",
        ))


def _parse_model(doc: dict[str, Any], path: str, result: SmlParseResult) -> None:
    name = doc.get("unique_name", "")
    if not name:
        result.errors.append(f"{path}: model missing 'unique_name'")
        return

    relationships: list[SmlRelationship] = []
    for rel, item_path in list_items(doc, "relationships", path):
        text_fields(rel, item_path, "unique_name", "role_play")
        from_block = mapping_field(rel, "from", item_path)
        to_block = mapping_field(rel, "to", item_path)
        text_fields(from_block, f"{item_path}.from", "dataset")
        text_fields(to_block, f"{item_path}.to", "dimension", "level")
        join_columns = [
            value for value, _ in list_items(from_block, "join_columns", f"{item_path}.from", (str,))
        ]
        relationships.append(SmlRelationship(
            unique_name=rel.get("unique_name", ""),
            from_dataset=from_block.get("dataset", ""),
            from_join_columns=join_columns,
            to_dimension=to_block.get("dimension", ""),
            to_level=to_block.get("level", ""),
            role_play=rel.get("role_play", ""),
        ))

    metric_refs: list[str] = []
    metric_folders: dict[str, str] = {}
    for m, item_path in list_items(doc, "metrics", path, (dict, str)):
        if isinstance(m, dict):
            text_fields(m, item_path, "unique_name")
            metric_refs.append(m.get("unique_name", ""))
            if str(m.get("folder") or "").strip():
                metric_folders[m.get("unique_name", "")] = str(m["folder"]).strip()
        elif isinstance(m, str):
            metric_refs.append(m)

    dimension_refs: list[str] = []
    for d, item_path in list_items(doc, "dimensions", path, (dict, str)):
        if isinstance(d, dict):
            text_fields(d, item_path, "unique_name")
            dimension_refs.append(d.get("unique_name", ""))
        elif isinstance(d, str):
            dimension_refs.append(d)

    result.models.append(SmlModel(
        unique_name=name,
        label=doc.get("label", ""),
        description=doc.get("description", ""),
        relationships=relationships,
        metric_refs=metric_refs,
        metric_folders=metric_folders,
        dimension_refs=dimension_refs,
    ))


def _parse_dimension(doc: dict[str, Any], path: str, result: SmlParseResult) -> None:
    name = doc.get("unique_name", "")
    if not name:
        result.errors.append(f"{path}: dimension missing 'unique_name'")
        return

    hierarchies: list[SmlHierarchy] = []
    for h, item_path in list_items(doc, "hierarchies", path):
        text_fields(h, item_path, "unique_name", "label")
        levels = []
        for lvl, level_path in list_items(h, "levels", item_path, (dict, str)):
            if isinstance(lvl, dict):
                text_fields(lvl, level_path, "unique_name")
                lvl = lvl.get("unique_name", "")
            levels.append(lvl)
        hierarchies.append(SmlHierarchy(
            unique_name=h.get("unique_name", ""),
            label=h.get("label", ""),
            folder=str(h.get("folder") or "").strip(),
            levels=levels,
        ))

    level_attributes: list[SmlLevel] = []
    for la, item_path in list_items(doc, "level_attributes", path):
        text_fields(la, item_path, "unique_name", "label", "dataset", "name_column", "sort_column", "time_unit")
        key_columns = [value for value, _ in list_items(la, "key_columns", item_path, (str,))]
        level_attributes.append(SmlLevel(
            unique_name=la.get("unique_name", ""),
            label=la.get("label", ""),
            dataset=la.get("dataset", ""),
            name_column=la.get("name_column", ""),
            key_columns=key_columns,
            sort_column=la.get("sort_column", ""),
            time_unit=la.get("time_unit", ""),
            is_unique_key=la.get("is_unique_key", False),
        ))

    result.dimensions.append(SmlDimension(
        unique_name=name,
        label=doc.get("label", ""),
        description=doc.get("description", ""),
        dim_type=doc.get("type", "standard"),
        is_degenerate=doc.get("is_degenerate", False),
        hierarchies=hierarchies,
        level_attributes=level_attributes,
    ))


def _parse_dataset(doc: dict[str, Any], path: str, result: SmlParseResult) -> None:
    name = doc.get("unique_name", "")
    if not name:
        result.errors.append(f"{path}: dataset missing 'unique_name'")
        return

    text_fields(doc, path, "table", "sql", "connection_id")
    columns: list[SmlColumn] = []
    for col, item_path in list_items(doc, "columns", path):
        text_fields(col, item_path, "name", "data_type", "sql")
        columns.append(SmlColumn(
            name=col.get("name", ""),
            data_type=col.get("data_type", ""),
            sql=col.get("sql"),
        ))

    result.datasets.append(SmlDataset(
        unique_name=name,
        label=doc.get("label", ""),
        table=doc.get("table", ""),
        sql=doc.get("sql"),
        connection_id=doc.get("connection_id", ""),
        description=doc.get("description", ""),
        columns=columns,
    ))


def _parse_metric(doc: dict[str, Any], path: str, result: SmlParseResult) -> None:
    name = doc.get("unique_name", "")
    if not name:
        result.errors.append(f"{path}: metric missing 'unique_name'")
        return

    text_fields(doc, path, "calculation_method", "dataset", "column", "format", "folder")
    sa_raw = mapping_field(doc, "semi_additive", path, nullable=True)
    text_fields(sa_raw, f"{path}.semi_additive", "position")
    semi_additive = SmlSemiAdditive(position=sa_raw.get("position", "")) if sa_raw else None

    result.metrics.append(SmlMetric(
        unique_name=name,
        label=doc.get("label", ""),
        description=doc.get("description", ""),
        calculation_method=doc.get("calculation_method", ""),
        dataset=doc.get("dataset", ""),
        column=doc.get("column", ""),
        format=doc.get("format", ""),
        folder=doc.get("folder", ""),
        is_hidden=doc.get("is_hidden", False),
        semi_additive=semi_additive,
        unrelated_dimensions_handling=doc.get("unrelated_dimensions_handling", ""),
    ))


def _parse_row_security(doc: dict[str, Any], path: str, result: SmlParseResult) -> None:
    name = doc.get("unique_name", "")
    if not name:
        result.warnings.append(make_import_warning(
            code="atscale.row_security_skipped",
            params={"reason": "missing_unique_name"},
            detail="row_security entry missing 'unique_name' — skipped",
        ))
        return
    text_fields(doc, path, "dimension", "attribute")
    result.row_security_rules.append(SmlRowSecurity(
        unique_name=name,
        label=doc.get("label", ""),
        dimension=doc.get("dimension", ""),
        attribute=doc.get("attribute", ""),
    ))
    result.warnings.append(make_import_warning(
        code="atscale.row_security_manual",
        params={"rule": name},
        detail=(
            f"Row security rule '{name}' found — imported model requires manual "
            "security configuration in Tessallite before use"
        ),
    ))


def _parse_calculation(doc: dict[str, Any], path: str, result: SmlParseResult) -> None:
    name = doc.get("unique_name", "")
    if not name:
        result.errors.append(f"{path}: calculation missing 'unique_name'")
        return

    text_fields(doc, path, "expression", "format", "mdx_aggregation_function")
    result.calculations.append(SmlCalculation(
        unique_name=name,
        label=doc.get("label", ""),
        description=doc.get("description", ""),
        expression=doc.get("expression", ""),
        format=doc.get("format", ""),
        is_hidden=doc.get("is_hidden", False),
        mdx_aggregation_function=doc.get("mdx_aggregation_function", ""),
    ))
