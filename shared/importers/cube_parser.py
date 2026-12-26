"""Parse Cube.dev YAML data models into intermediate structures.

Cube uses YAML files with a top-level ``cubes:`` key containing cube
definitions. Each cube has measures, dimensions, joins, segments,
hierarchies, and pre_aggregations.

Only YAML models are supported; JavaScript dynamic models are not parseable.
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
class CubeDimension:
    name: str
    sql: str = ""
    dim_type: str = "string"  # string, number, time, boolean, geo
    title: str = ""
    description: str = ""
    primary_key: bool = False
    public: bool = True
    format: str = ""
    sub_query: bool = False


@dataclass
class CubeMeasure:
    name: str
    sql: str = ""
    measure_type: str = "count"
    title: str = ""
    description: str = ""
    format: str = ""
    public: bool = True
    rolling_window: dict[str, Any] | None = None
    filters: list[dict[str, Any]] = field(default_factory=list)
    drill_members: list[str] = field(default_factory=list)
    multi_stage: bool = False


@dataclass
class CubeJoin:
    name: str
    sql: str = ""
    relationship: str = ""  # one_to_one, one_to_many, many_to_one, many_to_many


@dataclass
class CubeSegment:
    name: str
    sql: str = ""
    title: str = ""
    description: str = ""


@dataclass
class CubeHierarchy:
    name: str
    title: str = ""
    levels: list[str] = field(default_factory=list)


@dataclass
class CubeDefinition:
    name: str
    sql_table: str = ""
    sql: str = ""
    title: str = ""
    description: str = ""
    data_source: str = "default"
    public: bool = True
    extends: str = ""
    measures: list[CubeMeasure] = field(default_factory=list)
    dimensions: list[CubeDimension] = field(default_factory=list)
    joins: list[CubeJoin] = field(default_factory=list)
    segments: list[CubeSegment] = field(default_factory=list)
    hierarchies: list[CubeHierarchy] = field(default_factory=list)


@dataclass
class CubeParseResult:
    cubes: list[CubeDefinition] = field(default_factory=list)
    warnings: list[ImportWarningResponse] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class CubeParseError(Exception):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__(f"{len(errors)} parse error(s): {'; '.join(errors[:5])}")


def parse_cube_yaml(content: str, *, filename: str = "Cube YAML") -> CubeParseResult:
    """Parse a single Cube YAML file."""
    try:
        doc = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise CubeParseError([f"{filename}: invalid YAML: {exc}"]) from exc
    if not isinstance(doc, dict):
        raise CubeParseError([f"{filename}: YAML root must be a mapping"])

    return _parse_document(doc, filename)


def _parse_document(doc: dict[str, Any], filename: str) -> CubeParseResult:
    result = CubeParseResult()
    try:
        for raw, path in list_items(doc, "cubes", filename):
            cube = _parse_cube(raw, path, result)
            if cube:
                result.cubes.append(cube)
    except YamlStructureError as exc:
        raise CubeParseError([str(exc)]) from exc

    if not result.cubes:
        result.errors.append(
            "No cubes found. Ensure the YAML has a 'cubes:' top-level key "
            "with Cube.dev model definitions."
        )

    if result.errors:
        raise CubeParseError(result.errors)

    return result


def parse_cube_project(files: dict[str, str]) -> CubeParseResult:
    """Parse multiple Cube YAML files (a project directory)."""
    combined = CubeParseResult()
    skipped_errors: list[str] = []

    for filename, content in sorted(files.items()):
        if not filename.endswith((".yml", ".yaml")):
            continue
        try:
            doc = yaml.safe_load(content)
        except yaml.YAMLError:
            skipped_errors.append(f"{filename}: invalid YAML")
            combined.warnings.append(make_import_warning(
                code="cube.file_skipped",
                params={"file": filename, "reason": "invalid_yaml"},
                detail=f"Skipped {filename}: invalid YAML",
            ))
            continue

        if not isinstance(doc, dict):
            continue
        if "cubes" not in doc:
            continue

        try:
            partial = _parse_document(doc, filename)
        except CubeParseError as exc:
            skipped_errors.extend(exc.errors)
            reason = "; ".join(exc.errors[:3])
            combined.warnings.append(make_import_warning(
                code="cube.file_skipped",
                params={"file": filename, "reason": reason},
                detail=f"Skipped {filename}: {reason}",
            ))
            continue
        combined.cubes.extend(partial.cubes)
        extend_known_import_warnings(combined.warnings, partial.warnings)

    if not combined.cubes:
        combined.errors.append("No cubes found in any YAML file")
        raise CubeParseError(combined.errors + skipped_errors)

    return combined


def _parse_cube(raw: dict[str, Any], path: str, result: CubeParseResult) -> CubeDefinition | None:
    text_fields(raw, path, "name", "sql_table", "sql", "title", "description", "data_source", "extends")
    name = raw.get("name", "")
    if not name:
        result.errors.append(f"{path}: cube entry missing 'name'")
        return None

    cube = CubeDefinition(
        name=name,
        sql_table=raw.get("sql_table", ""),
        sql=raw.get("sql", ""),
        title=raw.get("title", ""),
        description=raw.get("description", ""),
        data_source=raw.get("data_source", "default"),
        public=raw.get("public", True),
        extends=raw.get("extends", ""),
    )

    for m, item_path in list_items(raw, "measures", path):
        item_path = f"{item_path} ('{m.get('name', '')}')"
        text_fields(m, item_path, "name", nullable=False)
        text_fields(m, item_path, "sql", "type", "title", "description", "format")
        cube.measures.append(_parse_measure(m, item_path))

    for d, item_path in list_items(raw, "dimensions", path):
        text_fields(d, item_path, "name", nullable=False)
        text_fields(d, item_path, "sql", "type", "title", "description", "format")
        cube.dimensions.append(_parse_dimension(d))

    for j, item_path in list_items(raw, "joins", path):
        text_fields(j, item_path, "name", "sql", "relationship")
        cube.joins.append(CubeJoin(
            name=j.get("name", ""),
            sql=j.get("sql", ""),
            relationship=j.get("relationship", ""),
        ))

    for s, item_path in list_items(raw, "segments", path):
        text_fields(s, item_path, "name", "sql", "title", "description")
        cube.segments.append(CubeSegment(
            name=s.get("name", ""),
            sql=s.get("sql", ""),
            title=s.get("title", ""),
            description=s.get("description", ""),
        ))

    for h, item_path in list_items(raw, "hierarchies", path):
        text_fields(h, item_path, "name", nullable=False)
        text_fields(h, item_path, "title")
        level_names = []
        for level, level_path in list_items(h, "levels", item_path, (dict, str)):
            if isinstance(level, dict):
                text_fields(level, level_path, "name", nullable=False)
                level = level.get("name", "")
            level_names.append(level)
        cube.hierarchies.append(CubeHierarchy(
            name=h.get("name", ""),
            title=h.get("title", ""),
            levels=level_names,
        ))

    return cube


def _parse_measure(raw: dict[str, Any], path: str) -> CubeMeasure:
    rolling = mapping_field(raw, "rolling_window", path, nullable=True)
    drill = [item for item, _ in list_items(raw, "drill_members", path, (str,))]
    filters = []
    for item, item_path in list_items(raw, "filters", path):
        text_fields(item, item_path, "sql")
        filters.append(item)

    return CubeMeasure(
        name=raw.get("name", ""),
        sql=raw.get("sql", ""),
        measure_type=raw.get("type", "number"),
        title=raw.get("title", ""),
        description=raw.get("description", ""),
        format=raw.get("format", ""),
        public=raw.get("public", True),
        rolling_window=rolling or None,
        filters=filters,
        drill_members=drill,
        multi_stage=raw.get("multi_stage", False),
    )


def _parse_dimension(raw: dict[str, Any]) -> CubeDimension:
    return CubeDimension(
        name=raw.get("name", ""),
        sql=raw.get("sql", ""),
        dim_type=raw.get("type", "string"),
        title=raw.get("title", ""),
        description=raw.get("description", ""),
        primary_key=raw.get("primary_key", False),
        public=raw.get("public", True),
        format=raw.get("format", ""),
        sub_query=raw.get("sub_query", False),
    )
