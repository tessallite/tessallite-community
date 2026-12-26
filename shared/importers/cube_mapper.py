"""Map parsed Cube.dev models to Tessallite project bundle format.

Converts CubeParseResult into the same JSON structure that
parse_model_yaml / parse_project_yaml produce, so the existing
project_rehydrator can consume it directly.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field, replace
from typing import Any

from shared.connector_qualify import safe_ident
from shared.importers.cube_parser import (
    CubeDefinition,
    CubeMeasure,
    CubeParseResult,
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
from shared.schemas.measure_formats import canonical_format
from shared.semantic.uda_expansion import uda_table_qualifier_matches


_MEASURE_TYPE_MAP: dict[str, str] = {
    "count": "count",
    "count_distinct": "count_distinct",
    "count_distinct_approx": "count_distinct",
    "sum": "sum",
    # Bug-6591: canonical token is "avg" (VALID_DEFAULT_AGGS), not "average".
    # "average" saved cleanly but failed late at query time (no AVERAGE() SQL
    # function); the runtime renderer only understands the canonical set.
    "avg": "avg",
    "min": "min",
    "max": "max",
}

# F-020-08: Cube measure types Tessallite cannot represent faithfully. They
# are kept OUT of _MEASURE_TYPE_MAP so they fall to the warning path and
# import as disabled measures instead of silently collapsing to SUM:
#   - running_total: a cumulative series, not a SUM of the slice;
#   - number: an arbitrary SQL expression over the cube, not a column agg.
# The coverage matrix documents these as "Warning"; previously no warning
# fired and the queried result was a confidently wrong flat SUM.
_UNREPRESENTABLE_MEASURE_TYPES: dict[str, str] = {
    "running_total": (
        "Cube measure '%s' is a running_total (cumulative series) — "
        "Tessallite cannot compute it as a column aggregation. Imported as "
        "a disabled measure; recreate it as a time-variant calculated measure."
    ),
    "number": (
        "Cube measure '%s' is a calculated 'number' type — Tessallite cannot "
        "bind it to a single column aggregation. Imported as a disabled "
        "measure; recreate it as a calculated measure."
    ),
}

_DIM_TYPE_MAP: dict[str, str] = {
    "string": "string",
    "number": "numeric",
    "time": "timestamp",
    "boolean": "boolean",
    "geo": "string",
}

_SIMPLE_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_.]*$")
_CUBE_MACRO_RE = re.compile(r"^\{([a-zA-Z_][a-zA-Z0-9_]*)\}\.([a-zA-Z_][a-zA-Z0-9_]*)$")


@dataclass
class MapResult:
    bundle: dict[str, Any]
    warnings: list[ImportWarningResponse] = field(default_factory=list)


def map_cube_to_tessallite(
    parsed: CubeParseResult,
    project_name: str = "cube-import",
    project_display_name: str = "Cube Import",
) -> MapResult:
    warnings: list[ImportWarningResponse] = []
    extend_known_import_warnings(warnings, parsed.warnings)

    models: list[dict[str, Any]] = []
    for cube in _resolve_extends(parsed.cubes, warnings):
        if not cube.public:
            warnings.append(make_import_warning(
                code="cube.cube_skipped",
                params={"cube": cube.name, "reason": "private"},
                detail=f"Cube '{cube.name}' is not public — skipped",
            ))
            continue
        if cube.sql:
            warnings.append(make_import_warning(
                code="cube.sql_cube_skipped",
                params={"cube": cube.name},
                detail=f"Cube '{cube.name}' was skipped because its custom SQL cannot be imported.",
            ))
            continue
        snap = _map_cube(cube, warnings)
        models.append(snap)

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


def _resolve_extends(
    cubes: list[CubeDefinition], warnings: list[ImportWarningResponse],
) -> list[CubeDefinition]:
    """Give each extending cube the members it inherits.

    A cube that ``extends`` another has the parent's measures, dimensions,
    joins, segments and hierarchies, with its own members replacing same-named
    ones, and the parent's table unless it names its own. A parent that is
    missing, or a cycle, leaves the cube with its own members and a warning.
    """
    by_name = {cube.name: cube for cube in cubes}
    resolved: dict[str, CubeDefinition | None] = {}
    resolving: set[str] = set()

    def _merge(parent: list, child: list) -> list:
        own = {member.name for member in child}
        return [member for member in parent if member.name not in own] + list(child)

    def _resolve(cube: CubeDefinition) -> CubeDefinition | None:
        if cube.name in resolved:
            return resolved[cube.name]
        if cube.name in resolving:
            return None
        result = cube
        if cube.extends:
            parent = by_name.get(cube.extends)
            resolving.add(cube.name)
            base = _resolve(parent) if parent is not None else None
            resolving.remove(cube.name)
            if base is None:
                warnings.append(make_import_warning(
                    code="cube.extends_unresolved",
                    params={"cube": cube.name, "parent": cube.extends},
                    detail=(
                        f"Cube '{cube.name}' extends '{cube.extends}', but its "
                        "inheritance chain is incomplete or cyclic; "
                        "only the cube's own members were imported."
                    ),
                ))
                resolved[cube.name] = None
                return None
            own_source = bool(cube.sql_table or cube.sql)
            result = replace(
                cube,
                sql_table=cube.sql_table if own_source else base.sql_table,
                sql=cube.sql if own_source else base.sql,
                measures=_merge(base.measures, cube.measures),
                dimensions=_merge(base.dimensions, cube.dimensions),
                joins=_merge(base.joins, cube.joins),
                segments=_merge(base.segments, cube.segments),
                hierarchies=_merge(base.hierarchies, cube.hierarchies),
            )
        resolved[cube.name] = result
        return result

    return [_resolve(cube) or cube for cube in cubes]


def _map_cube(
    cube: CubeDefinition,
    warnings: list[ImportWarningResponse],
) -> dict[str, Any]:
    gen = _id_gen()
    model_id = gen()
    source_id = gen()

    table_ref = cube.sql_table or cube.name
    table_id = gen()
    tables = [{
        "id": table_id,
        "model_id": model_id,
        "source_id": source_id,
        "physical_name": table_ref,
        "alias": table_ref,
        "display_name": table_ref,
        "description": cube.description or "",
        "table_type": "fact",
    }]

    columns: list[dict[str, Any]] = []
    col_map: dict[str, str] = {}

    def _column(phys_name: str, data_type: str) -> str:
        existing = next((c for c in columns if c["column_name"] == phys_name), None)
        if existing is not None:
            return existing["id"]
        columns.append(physical_column_row(table_id, phys_name, data_type))
        return columns[-1]["id"]

    for dim in cube.dimensions:
        if not dim.public:
            warnings.append(make_import_warning(
                code="cube.element_skipped",
                params={
                    "element_type": "dimension",
                    "element_name": dim.name,
                    "cube": cube.name,
                    "reason": "private",
                },
                detail=(
                    f"Dimension '{dim.name}' in cube '{cube.name}' is private "
                    "and was skipped"
                ),
            ))
            continue
        phys_name, is_expr = _registered_column(dim.sql, dim.name, cube)
        if is_expr:
            warnings.append(make_import_warning(
                code="cube.expression_manual",
                params={
                    "element_type": "dimension",
                    "element_name": dim.name,
                    "cube": cube.name,
                },
                detail=(
                    f"Dimension '{dim.name}' in cube '{cube.name}' uses an SQL "
                    "expression — source column binding requires manual setup"
                ),
            ))
        if phys_name is not None:
            col_map[dim.name] = _column(phys_name, _DIM_TYPE_MAP.get(dim.dim_type, "string"))

    # A Cube ``count`` without ``sql`` counts rows. A primary key is never
    # NULL, so counting it counts the rows; the key column is a physical
    # column even when its dimension is private.
    key_dim = next((d for d in cube.dimensions if d.primary_key), None)
    key_name, key_is_expr = (
        _registered_column(key_dim.sql, key_dim.name, cube) if key_dim else ("", True)
    )

    imported_measures: list[CubeMeasure] = []
    filtered_measures: list[CubeMeasure] = []
    foreign_measures: set[str] = set()
    for measure in cube.measures:
        if not measure.public:
            warnings.append(make_import_warning(
                code="cube.element_skipped",
                params={
                    "element_type": "measure",
                    "element_name": measure.name,
                    "cube": cube.name,
                    "reason": "private",
                },
                detail=(
                    f"Measure '{measure.name}' in cube '{cube.name}' is private "
                    "and was skipped"
                ),
            ))
            continue
        if measure.filters:
            filtered_measures.append(measure)
            continue
        imported_measures.append(measure)
        if not measure.sql and measure.measure_type == "count":
            if not key_is_expr:
                col_map[measure.name] = _column(
                    key_name, _DIM_TYPE_MAP.get(key_dim.dim_type, "string"),
                )
            continue
        phys_name, is_expr = _registered_column(measure.sql, measure.name, cube)
        if is_expr:
            warnings.append(make_import_warning(
                code="cube.expression_manual",
                params={
                    "element_type": "measure",
                    "element_name": measure.name,
                    "cube": cube.name,
                },
                detail=(
                    f"Measure '{measure.name}' in cube '{cube.name}' uses an SQL "
                    "expression — source column binding requires manual setup"
                ),
            ))
        if phys_name is None:
            foreign_measures.add(measure.name)
        else:
            col_map[measure.name] = _column(phys_name, "numeric")

    for segment in cube.segments:
        warnings.append(make_import_warning(
            code="cube.segment_skipped",
            params={"segment": segment.name, "cube": cube.name},
            detail=(
                f"Segment '{segment.name}' in cube '{cube.name}' was not imported "
                f"(condition: {segment.sql}). Recreate it as a persona filter or "
                "a filtered measure."
            ),
        ))

    dims_out: list[dict[str, Any]] = []
    for dim in cube.dimensions:
        if not dim.public:
            continue
        is_time = dim.dim_type == "time"
        dims_out.append({
            "id": gen(),
            "model_id": model_id,
            "name": dim.name,
            "display_name": dim.title or _humanize(dim.name),
            "description": dim.description or None,
            "source_column_id": col_map.get(dim.name),
            "is_time_dim": is_time,
        })

    measures_out: list[dict[str, Any]] = []
    for m in imported_measures:
        agg = _MEASURE_TYPE_MAP.get(m.measure_type, "sum")
        invalid_reason: str | None = None
        if m.measure_type in _UNREPRESENTABLE_MEASURE_TYPES:
            invalid_reason = (
                _UNREPRESENTABLE_MEASURE_TYPES[m.measure_type] % m.name
            )
            warnings.append(make_import_warning(
                code="cube.measure_disabled",
                params={
                    "measure": m.name,
                    "cube": cube.name,
                    "reason": m.measure_type,
                },
                detail=invalid_reason,
            ))
        elif m.measure_type not in _MEASURE_TYPE_MAP:
            invalid_reason = (
                f"Unsupported measure type '{m.measure_type}' for '{m.name}' "
                f"in cube '{cube.name}' — imported as a disabled measure "
                f"(defaulted to 'sum')."
            )
            warnings.append(make_import_warning(
                code="cube.measure_disabled",
                params={
                    "measure": m.name,
                    "cube": cube.name,
                    "reason": m.measure_type or "unknown",
                },
                detail=invalid_reason,
            ))
        elif m.name in foreign_measures:
            invalid_reason = (
                f"Cube measure '{m.name}' reads a column of another cube, which "
                "imports as a separate model — imported as a disabled measure. "
                "Join the table in the Model Builder and bind its column."
            )
        elif m.name not in col_map:
            invalid_reason = (
                f"Cube measure '{m.name}' counts rows, but cube '{cube.name}' "
                "declares no primary-key column to count — imported as a "
                "disabled measure. Recreate it as a count of a column that is "
                "never empty."
            )
            warnings.append(make_import_warning(
                code="cube.measure_disabled",
                params={
                    "measure": m.name,
                    "cube": cube.name,
                    "reason": "count_without_primary_key",
                },
                detail=invalid_reason,
            ))

        # A rolling window or a multi-stage calculation has no Tessallite
        # expression to import: as a plain aggregation it would return a
        # different number, so it is imported disabled (as running_total is).
        if m.rolling_window:
            invalid_reason = invalid_reason or (
                f"Cube measure '{m.name}' uses rolling_window — imported as a "
                "disabled measure; recreate it as a time variant."
            )
            warnings.append(make_import_warning(
                code="cube.rolling_window_manual",
                params={"measure": m.name, "cube": cube.name},
                detail=(
                    f"Measure '{m.name}' in cube '{cube.name}' uses "
                    "rolling_window — manual configuration needed in Tessallite"
                ),
            ))
        if m.multi_stage:
            invalid_reason = invalid_reason or (
                f"Cube measure '{m.name}' is multi_stage — imported as a "
                "disabled measure; recreate it as a calculated measure."
            )
            warnings.append(make_import_warning(
                code="cube.multi_stage_manual",
                params={"measure": m.name, "cube": cube.name},
                detail=(
                    f"Measure '{m.name}' in cube '{cube.name}' is multi_stage — "
                    "review calculation in Tessallite"
                ),
            ))

        measures_out.append({
            "id": gen(),
            "model_id": model_id,
            "name": m.name,
            "display_name": m.title or _humanize(m.name),
            "description": m.description or None,
            "source_column_id": col_map.get(m.name),
            "measure_type": "standard",
            "default_agg": agg,
            "is_invalid": invalid_reason is not None,
            "invalid_reason": invalid_reason,
            "format": _measure_format(m, warnings),
            "semi_additive_behavior": None,
        })

    # F-020-07: Cube joins point at OTHER cubes, which become separate
    # Tessallite models — they cannot be represented as intra-model joins.
    # The previous code emitted rows with `to_cube`/`relationship` columns the
    # `Join` ORM does not have, so `insert(Join).values(**row)` raised
    # "Unconsumed column names" and crashed every import of a cube with joins.
    # Drop the join rows and warn per join, matching the dbt foreign-entity
    # approach.
    joins_out: list[dict[str, Any]] = []
    for join in cube.joins:
        warnings.append(make_import_warning(
            code="cube.join_manual",
            params={"cube": cube.name, "join": join.name},
            detail=(
                f"Cube '{cube.name}' join to '{join.name}' "
                f"(relationship '{join.relationship}') skipped — Cube joins "
                "reference other cubes, which import as separate Tessallite "
                "models. Configure the join manually in the Model Builder."
            ),
        ))

    hier_out: list[dict[str, Any]] = []
    for hier in cube.hierarchies:
        h_id = gen()
        levels_out = []
        skipped = []
        for lvl in hier.levels:
            key_col = col_map.get(lvl)
            if key_col is None:
                skipped.append(lvl)
                continue
            levels_out.append({
                "id": gen(),
                "hierarchy_id": h_id,
                "name": lvl,
                "ordinal": len(levels_out),
                "key_attribute_id": key_col,
                "key_attribute_source": "physical_column",
            })
        if skipped:
            warnings.append(make_import_warning(
                code="cube.hierarchy_levels_skipped",
                params={
                    "hierarchy": hier.name,
                    "cube": cube.name,
                    "count": len(skipped),
                },
                detail=(
                    f"Hierarchy '{hier.name}' in cube '{cube.name}': skipped "
                    f"levels {skipped} — dimension not found or not public"
                ),
            ))
        if not levels_out:
            continue
        hier_out.append({
            "id": h_id,
            "model_id": model_id,
            "name": _slugify(hier.name or cube.name),
            "type": "explicit",
            "levels": levels_out,
        })

    udas_out: list[dict[str, Any]] = []
    uda_refs_out: list[dict[str, Any]] = []
    time_dims = [d for d in cube.dimensions if d.dim_type == "time" and d.public]
    for td in time_dims:
        if any(td.name in h.levels for h in cube.hierarchies):
            continue
        h_id = gen()
        time_col_id = col_map.get(td.name)
        phys_name, is_expr = _registered_column(td.sql, td.name, cube)
        if phys_name is None:
            continue
        if is_expr:
            extract_source = f"({td.sql})"
        else:
            extract_source = safe_ident(phys_name)
        level_entries = []
        for i, lvl in enumerate(["Year", "Quarter", "Month", "Day"]):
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
            "slug": _slugify(cube.name),
            "display_name": cube.title or _humanize(cube.name),
            "description": cube.description or None,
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
            "display_name": "Cube Import Source",
            "config": {},
        }],
        "data_targets": [],
    }
    if filtered_measures:
        own = {"CUBE", "TABLE", cube.name}
        physical_types = {}
        for dim in cube.dimensions:
            name, is_expr = _physical_col_name(dim.sql, dim.name, local_qualifiers=own)
            if not is_expr and not dim.sub_query and dim.dim_type != "geo":
                physical_types[name.lower()] = _DIM_TYPE_MAP.get(dim.dim_type, "string")
        for measure in filtered_measures:
            _add_filtered_cube_measure(snapshot, cube, measure, table_id, physical_types, warnings)
    return snapshot


def _filtered_column_sql(sql: str, logical_name: str, own: set[str]) -> str | None:
    """Render a column, leaving authored qualifiers for same-table validation."""
    name, is_expr = _physical_col_name(sql, logical_name, local_qualifiers=own)
    if is_expr:
        return None
    # Without SQL the logical name is one physical identifier, even with dots.
    return name if sql and "." in name else safe_ident(name)


def _add_filtered_cube_measure(
    snapshot: dict[str, Any],
    cube: CubeDefinition,
    measure: CubeMeasure,
    table_id: str,
    physical_types: dict[str, str],
    warnings: list[ImportWarningResponse],
) -> None:
    """Carry the measure over a computed attribute on this cube's own table."""
    agg = _MEASURE_TYPE_MAP.get(measure.measure_type)
    conditions = [
        _local_sql(item.get("sql") if isinstance(item, dict) else None, cube)
        for item in measure.filters
    ]
    if measure.sql:
        value = _filtered_column_sql(measure.sql, measure.name, {"CUBE", "TABLE", cube.name})
        if value is None:
            value = _local_sql(measure.sql, cube)
    else:
        value = "1" if measure.measure_type == "count" else None
    reason = None
    if agg is None or measure.rolling_window or measure.multi_stage:
        reason = "The aggregation or calculation stage has no equivalent."
    elif value is None or any(condition is None for condition in conditions):
        reason = "The value and each filter must resolve to SQL over this cube's own table."
    elif measure_name_taken(snapshot, measure.name):
        reason = "The measure name is already in use."
    else:
        try:
            row = add_filtered_measure(
                snapshot,
                table_id=table_id,
                measure={
                    "name": measure.name,
                    "display_name": measure.title or _humanize(measure.name),
                    "description": measure.description or None,
                    "default_agg": agg,
                },
                conditions=[c for c in conditions if c is not None],
                value=value,
                column_types=physical_types,
            )
        except ValueError as exc:
            reason = str(exc)

    if reason is not None:
        warnings.append(make_import_warning(
            code="cube.measure_filter_manual",
            params={"measure": measure.name, "cube": cube.name, "reason": reason},
            detail=(
                f"Measure '{measure.name}' in cube '{cube.name}' was skipped because "
                f"its filters cannot be imported. {reason} Recreate the measure with its filters."
            ),
        ))
        return

    row["format"] = _measure_format(measure, warnings)
    warnings.append(make_import_warning(
        code="cube.measure_filter_imported",
        params={"measure": measure.name, "cube": cube.name},
        detail=(
            f"Measure '{measure.name}' in cube '{cube.name}' was imported as a "
            "measure over an unvalidated computed attribute that carries its "
            "filters. Configure the connection, sync the table's source columns "
            "and validate the attribute."
        ),
    ))


# ``{CUBE}.col`` / ``{TABLE}.col`` / ``{<cube>}.col`` name a column of the
# cube's table; ``{member}`` / ``{CUBE.member}`` name a dimension of the cube.
_CUBE_REF_RE = re.compile(
    r"\$?\{([A-Za-z_][A-Za-z0-9_]*)(?:\.([A-Za-z_][A-Za-z0-9_]*))?\}"
    r"(?:\.([A-Za-z_][A-Za-z0-9_]*))?"
)


def _local_sql(sql: Any, cube: CubeDefinition) -> str | None:
    """SQL over the cube's own table, or None when it reaches anything else."""
    if not isinstance(sql, str) or not sql.strip():
        return None
    dimensions = {d.name: d for d in cube.dimensions}
    own = {"CUBE", "TABLE", cube.name}
    unresolved = False

    def _substitute(match: re.Match) -> str:
        nonlocal unresolved
        ref, member, column = match.groups()
        if ref in own and member is None and column:
            return safe_ident(column)
        name = member if ref in own else (ref if member is None else None)
        dim = dimensions.get(name) if column is None and name is not None else None
        if dim is not None and not dim.sub_query:
            resolved = _filtered_column_sql(dim.sql, dim.name, own)
            if resolved is not None:
                return resolved
        unresolved = True
        return match.group(0)

    out = _CUBE_REF_RE.sub(_substitute, sql).strip()
    if unresolved or "{" in out or "}" in out:
        return None
    return out


def _measure_format(measure: CubeMeasure, warnings: list[ImportWarningResponse]) -> str | None:
    """The measure's format token; a pattern no token displays is dropped with a warning."""
    token = canonical_format(measure.format or None)
    if measure.format and token is None:
        warnings.append(make_import_warning(
            code="cube.format_unmapped",
            params={"measure": measure.name, "format": measure.format},
            detail=(f"Format '{measure.format}' of '{measure.name}' has no Tessallite "
                    "format; the measure is imported unformatted"),
        ))
    return token


def _slugify(name: str) -> str:
    # Bug-7622: delegate to the shared BI-safe generator so digit-leading and
    # symbol-only names produce a valid slug instead of one that later trips
    # validate_bi_safe_slug and raises an uncaught 500 in the import endpoint.
    return slugify(name, fallback="cube_model", separator="_")


def _humanize(name: str) -> str:
    return name.replace("_", " ").replace("-", " ").title()


def _physical_col_name(
    sql: str, logical_name: str, *, local_qualifiers: set[str],
) -> tuple[str, bool]:
    """Resolve the physical column name from a Cube sql field.

    Returns (column_name, is_expression). Simple identifiers use the sql
    value directly; expressions fall back to the logical name.
    """
    if not sql:
        return logical_name, False
    if _SIMPLE_IDENT_RE.match(sql):
        return sql, False
    m = _CUBE_MACRO_RE.match(sql)
    if m and m.group(1) in local_qualifiers:
        return m.group(2), False
    return logical_name, True


def _registered_column(sql: str, logical_name: str, cube: CubeDefinition) -> tuple[str | None, bool]:
    """The column of this cube's own table a member registers, and whether it needs manual setup.

    The column is None when the member names a column of another cube or table:
    that cube imports as a separate model, so nothing here can stand for it.
    """
    own = {"CUBE", "TABLE", cube.name}
    name, is_expr = _physical_col_name(sql, logical_name, local_qualifiers=own)
    if is_expr:
        reference = _CUBE_REF_RE.fullmatch(sql.strip())
        foreign = reference is not None and reference.group(1) not in own and any(reference.groups()[1:])
        return (None if foreign else name), True
    # Without SQL the logical name is one physical identifier, even with dots.
    if not sql or "." not in name:
        return name, False
    *qualifier, column = name.split(".")
    table = {"physical_name": cube.sql_table or cube.name, "alias": cube.name}
    return (column, False) if uda_table_qualifier_matches(table, qualifier) else (None, True)


def _id_gen():
    def _next() -> str:
        return str(uuid.uuid4())
    return _next
