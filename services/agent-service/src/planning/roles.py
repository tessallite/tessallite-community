"""Field-role inference for analytical shape planning.

Role evidence, in priority order: model metadata (``is_time_dim``,
``time_grain``, ``data_type`` on the profile), then the typed expression of a
derived grouping or projection. Result-cell sampling is never used to invent
a semantic role (Bug-10110): month-named people and date-looking identifiers
stay categories unless metadata or a typed expression says otherwise.
"""
from __future__ import annotations

from typing import Any

from shared.connector_qualify import is_integer_type
from shared.semantic.period_key_encoding import ENCODINGS, is_known

from src.planning.contracts import SUPPORTING_VALUE, FieldRole
from src.planning.enums import AxisRole, ValueRole
from src.planning.measure_metadata import (
    CompoundFormulaMetadata,
    MeasureRoleMetadata,
)
from src.tools.expressions import (
    FUNCTIONS,
    Arith,
    DimRef,
    FieldRef,
    FuncCall,
    Literal,
    ProjRef,
    base_field_names,
)

# Calendar grains whose integer form is a cyclic part (month 1..12, quarter
# 1..4, week 1..53, day 1..31, hour 0..23) rather than a stable period key.
_CYCLIC_GRAINS = frozenset({"month", "quarter", "week", "day", "hour"})


def _row_values(rows: list[dict[str, Any]] | None, column: str) -> list[Any]:
    if not rows:
        return []
    return [row.get(column) for row in rows[:50] if isinstance(row, dict)]


def _grain_part_notes(
    time_grain: Any,
    data_type: Any,
    values: list[Any],
) -> list[str]:
    """Part notes for a metadata-declared time dimension.

    ``year`` is a stable key. A cyclic grain is a cyclic PART only when its
    declared ``data_type`` is integer-like; a date/timestamp-typed month is a
    period key. Bug-10110: when the type is unknown, do not invent part vs
    period from result values.
    """
    grain = str(time_grain).lower() if isinstance(time_grain, str) and time_grain else None
    if grain == "year":
        return ["year"]
    if grain not in _CYCLIC_GRAINS:
        return []
    if is_integer_type(data_type if isinstance(data_type, str) else None):
        return [f"{grain}_part", "cyclical_part_not_stable_trend_key"]
    return []


def _temporal_part_notes(part: str | None) -> list[str]:
    """Emit both Round-3 vocabularies: temporal_part=* and shaper *_part notes."""
    normalised = (part or "unknown").lower()
    notes = [f"temporal_part={normalised}", "stable_period_key_required"]
    part_map = {
        "month": "month_part",
        "mon": "month_part",
        "quarter": "quarter_part",
        "qtr": "quarter_part",
        "week": "week_part",
        "year": "year",
        # Bug-10144 / FC-02: weekday is not a month part. Mapping dow→month_part
        # made year+weekday compose into fabricated YYYY-MM periods.
        "dow": "dow_part",
        "isodow": "dow_part",
        "dayofweek": "dow_part",
    }
    mapped = part_map.get(normalised)
    if mapped and mapped != "year":
        notes.append(mapped)
    elif normalised == "year":
        notes.append("year")
    return notes


def _temporal_expression_source(node: FuncCall) -> str | None:
    if len(node.args) == 2 and isinstance(node.args[1], FieldRef):
        return node.args[1].name
    return None


def _expression_role(ref: DimRef) -> FieldRole | None:
    if not isinstance(ref.node, FuncCall):
        return None
    notes = [f"expression_function={ref.node.fn}"]
    if ref.node.fn == "date_trunc":
        grain = None
        first = ref.node.args[0] if ref.node.args else None
        if isinstance(first, Literal):
            grain = str(first.value).lower()
        notes.append(f"grain={grain}" if grain else "grain=unknown")
        return FieldRole(
            name=ref.alias,
            role=AxisRole.TEMPORAL,
            confidence="expression",
            source="expression",
            notes=notes + [f"base_fields={','.join(sorted(base_field_names(ref.node)))}"],
            temporal_source=_temporal_expression_source(ref.node),
        )
    if ref.node.fn in {"extract", "date_part"}:
        part = None
        first = ref.node.args[0] if ref.node.args else None
        if isinstance(first, Literal):
            part = str(first.value).lower()
        return FieldRole(
            name=ref.alias,
            role=AxisRole.TEMPORAL,
            confidence="expression",
            source="expression",
            notes=notes + _temporal_part_notes(part),
            temporal_source=_temporal_expression_source(ref.node),
        )
    return FieldRole(
        name=ref.alias,
        role=AxisRole.CATEGORY,
        confidence="expression",
        source="expression",
        notes=notes + ["scalar_expression_grouping"],
    )


def _is_value_function(fn: str) -> bool:
    """Aggregates, statistics and running/moving values are measure values;
    read from the expression registry so a new function needs no list here.
    Rank positions and tiles stay conservative categories."""
    spec = FUNCTIONS.get(fn)
    return spec is not None and (spec.is_aggregate or spec.category == "window_value")


def _computes_value(node: Any) -> bool:
    """Arithmetic, an aggregate or window value, or a call over one."""
    if isinstance(node, Arith):
        return True
    if isinstance(node, FuncCall):
        return _is_value_function(node.fn) or any(_computes_value(arg) for arg in node.args)
    return False


def _is_share_or_population_total(node: Any) -> bool:
    """A share of the total (ratio_to_total anywhere in the expression) or the
    population's own value (overall_avg, a value call over an empty window)."""
    if isinstance(node, FuncCall):
        if node.fn in {"ratio_to_total", "overall_avg"}:
            return True
        over = node.over
        if over is not None and not over.partition_by and not over.order_by and _is_value_function(node.fn):
            return True
        return any(_is_share_or_population_total(arg) for arg in node.args)
    if isinstance(node, Arith):
        return _is_share_or_population_total(node.left) or _is_share_or_population_total(node.right)
    return False


def _projection_role(ref: ProjRef) -> FieldRole:
    """Authoritative role for a declared computed projection (Bug-10110).

    Aggregates and arithmetic are values (including date MIN/MAX scalars).
    date_trunc / extract projections are temporal axes. Unknown nodes are
    conservative categories — never invent a measure or date from cell values.
    """
    node = ref.node
    notes = ["declared_projection"]
    if isinstance(node, FuncCall):
        notes.append(f"expression_function={node.fn}")
        if _is_value_function(node.fn):
            notes.append("projection_aggregate_value")
            return FieldRole(
                name=ref.alias,
                role=ValueRole.SINGLE_METRIC,
                confidence="expression",
                source="expression",
                notes=notes + [f"base_fields={','.join(ref.base_fields)}"],
                is_additive=True if node.fn == "sum" else False,
            )
        if node.fn == "date_trunc":
            grain = None
            first = node.args[0] if node.args else None
            if isinstance(first, Literal):
                grain = str(first.value).lower()
            notes.append(f"grain={grain}" if grain else "grain=unknown")
            return FieldRole(
                name=ref.alias,
                role=AxisRole.TEMPORAL,
                confidence="expression",
                source="expression",
                notes=notes + [f"base_fields={','.join(ref.base_fields)}"],
                temporal_source=_temporal_expression_source(node),
            )
        if node.fn in {"extract", "date_part"}:
            part = None
            first = node.args[0] if node.args else None
            if isinstance(first, Literal):
                part = str(first.value).lower()
            return FieldRole(
                name=ref.alias,
                role=AxisRole.TEMPORAL,
                confidence="expression",
                source="expression",
                notes=notes + _temporal_part_notes(part) + [
                    f"base_fields={','.join(ref.base_fields)}",
                ],
                temporal_source=_temporal_expression_source(node),
            )
    if isinstance(node, Arith):
        notes.append("projection_arithmetic_value")
        return FieldRole(
            name=ref.alias,
            role=ValueRole.SINGLE_METRIC,
            confidence="expression",
            source="expression",
            notes=notes + [f"base_fields={','.join(ref.base_fields)}"],
            is_additive=False,
        )
    if isinstance(node, FuncCall) and any(_computes_value(arg) for arg in node.args):
        # Bug-13436: a scalar call over a computed value (ROUND of a share) is
        # a value, not a category; a scalar call over a bare field stays a
        # conservative category below.
        notes.append("projection_scalar_over_value")
        return FieldRole(
            name=ref.alias,
            role=ValueRole.SINGLE_METRIC,
            confidence="expression",
            source="expression",
            notes=notes + [f"base_fields={','.join(ref.base_fields)}"],
            is_additive=False,
        )
    return FieldRole(
        name=ref.alias,
        role=AxisRole.CATEGORY,
        confidence="expression",
        source="expression",
        notes=notes + ["projection_unknown_conservative_category"],
    )


def _dimension_role(
    name: str,
    *,
    values: list[Any],
    model_profiles: Any,
) -> FieldRole:
    profile_role = _profile_dimension_role(model_profiles, name, values)
    if profile_role:
        return profile_role
    # Bug-10110: without metadata, stay category. Do not invent temporal roles
    # from date-looking strings or month-name samples.
    return FieldRole(
        name=name,
        role=AxisRole.CATEGORY,
        confidence="heuristic",
        source="dimension",
        notes=["dimension_default_category"],
    )


def _profile_dimension_role(
    model_profiles: Any,
    name: str,
    values: list[Any],
) -> FieldRole | None:
    if not model_profiles:
        return None
    profile = None
    if isinstance(model_profiles, dict):
        dimensions = model_profiles.get("dimensions") or {}
        profile = dimensions.get(name) if isinstance(dimensions, dict) else None
    else:
        dimensions = getattr(model_profiles, "dimensions", None)
        profile = dimensions.get(name) if isinstance(dimensions, dict) else None
    if not profile:
        return None

    def _get(key: str) -> Any:
        return profile.get(key) if isinstance(profile, dict) else getattr(profile, key, None)

    kind = _get("kind")
    is_time_dim = _get("is_time_dim")
    time_grain = _get("time_grain")
    encoding = _get("key_encoding")
    # Temporal identity and declarations are normalized at profile creation,
    # using the shared semantic owner. This consumer only assigns display roles.
    if _get("time_metadata_conflict"):
        return FieldRole(
            name=name, role=AxisRole.CATEGORY, confidence="metadata",
            source="dimension", notes=["profile_time_metadata_conflict"],
        )
    if (is_time_dim or kind in {"time", "temporal", "date"}) and is_known(encoding):
        spec = ENCODINGS[encoding]
        notes = [f"key_encoding={encoding}", f"time_grain={spec.unit}"]
        if spec.unit == "year":
            notes.append("year")
        elif spec.cyclic:
            notes.extend([f"{spec.unit}_part", "cyclical_part_not_stable_trend_key"])
        else:
            notes.append("declared_full_period_key")
        return FieldRole(
            name=name, role=AxisRole.TEMPORAL, confidence="metadata",
            source="dimension", notes=notes,
        )

    if is_time_dim or kind in {"time", "temporal", "date"}:
        notes = [
            f"profile_kind={kind or 'time'}",
            *_grain_part_notes(time_grain, _get("data_type"), values),
        ]
        if time_grain:
            notes.append(f"time_grain={time_grain}")
        return FieldRole(
            name=name,
            role=AxisRole.TEMPORAL,
            confidence="metadata",
            source="dimension",
            notes=notes,
        )
    if is_time_dim is False or kind in {"category", "categorical", "entity", "geo"}:
        return FieldRole(
            name=name,
            role=AxisRole.CATEGORY,
            confidence="metadata",
            source="dimension",
            notes=["profile_dimension_category"],
        )
    return None


def infer_field_roles(
    *,
    selected_measures: list[str],
    selected_dimensions: list[str],
    dimension_refs: list[DimRef],
    result_columns: list[str] | None,
    result_rows: list[dict[str, Any]] | None,
    model_profiles: Any,
    measure_metadata: dict[str, MeasureRoleMetadata],
    computed_label: str | None = None,
    compound_formula: CompoundFormulaMetadata | None = None,
    projection_refs: list[ProjRef] | None = None,
    dimension_sources: dict[str, str] | None = None,
) -> list[FieldRole]:
    roles: list[FieldRole] = []
    seen: set[str] = set()

    for measure in selected_measures:
        metadata = measure_metadata.get(measure)
        if metadata and metadata.is_time_variant:
            notes = metadata.as_trace()["notes"]
            roles.append(FieldRole(
                name=measure,
                role=ValueRole.TIME_VARIANT_MEASURE,
                confidence="metadata",
                source="measure",
                notes=[
                    f"variant_kind={metadata.variant_kind}",
                    f"canonical_variant_kind={metadata.canonical_variant_kind}",
                    f"variant_family={metadata.time_variant_family}",
                    *notes,
                ],
                is_additive=metadata.effective_is_additive(),
            ))
        else:
            notes = []
            is_additive: bool | None = None
            if metadata:
                notes.extend([
                    f"measure_type={metadata.measure_type}",
                    f"source_kind={metadata.source_kind}",
                    f"default_agg={metadata.default_agg}",
                ])
                notes.extend(metadata.additivity_notes)
                is_additive = metadata.effective_is_additive()
            roles.append(FieldRole(
                name=measure,
                role=ValueRole.SINGLE_METRIC,
                confidence="metadata",
                source="measure",
                notes=notes or ["measure_default_metric"],
                is_additive=is_additive,
            ))
        seen.add(measure)

    refs_by_alias = {ref.alias: ref for ref in dimension_refs}
    for dimension in selected_dimensions:
        ref = refs_by_alias.get(dimension)
        role = _expression_role(ref) if ref is not None and not ref.is_bare else None
        if role is None:
            model_name = dimension if dimension_sources is None else dimension_sources.get(dimension)
            role = _dimension_role(
                model_name or dimension,
                values=_row_values(result_rows, dimension),
                model_profiles=model_profiles if model_name else None,
            )
            role.name = dimension
        roles.append(role)
        seen.add(dimension)

    for proj in projection_refs or []:
        if proj.alias in seen:
            continue
        role = _projection_role(proj)
        # Bug-13436: the share and population total of a selected measure
        # describe that measure; they do not make the result multi-measure.
        if (
            isinstance(role.role, ValueRole)
            and proj.base_fields
            and set(proj.base_fields) <= set(selected_measures)
            and _is_share_or_population_total(proj.node)
        ):
            role.notes.append(SUPPORTING_VALUE)
        roles.append(role)
        seen.add(proj.alias)

    if computed_label:
        notes = ["computed_compound_result"]
        if compound_formula:
            notes.extend([
                f"operations={','.join(compound_formula.operation_kinds)}",
                f"denominators={','.join(compound_formula.denominator_refs)}",
                f"alignment_mode={compound_formula.alignment_mode or 'unknown'}",
                "multi_row" if compound_formula.is_multi_row else "scalar",
            ])
        roles.append(FieldRole(
            name=computed_label,
            role=ValueRole.COMPOUND_METRIC,
            confidence="expression",
            source="computed",
            notes=notes,
            is_additive=False,
        ))
        seen.add(computed_label)

    for column in result_columns or []:
        if column in seen:
            continue
        # Bug-10110: unselected result columns stay conservative categories.
        # Do not invent temporal/measure roles from cell samples.
        roles.append(FieldRole(
            name=column,
            role=AxisRole.CATEGORY,
            confidence="heuristic",
            source="dimension",
            notes=["unselected_result_column_conservative_category"],
        ))

    return roles
