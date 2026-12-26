"""Column definitions for a cross-database aggregate build."""
from __future__ import annotations

from typing import Mapping, Sequence

from shared.aggregate_stats import STAT_TYPES, dispersion_measure_names
from shared.aggregate_type_mapping import aggregate_result_type, grain_column_type
from shared.schemas.measure_kinds import is_calculated
from shared.semantic.aggregate_model_query import built_quantile_columns, is_optional_output
from shared.semantic.grain_resolver import ResolvedAggregateLayout, bound_ident
from shared.semantic.materialization_plan import exact_percentiles
from shared.semantic.variant_columns import is_variant


def aggregate_storage_columns(
    layout: ResolvedAggregateLayout,
    measures: Sequence,
    *,
    source_dialect: str,
    target_dialect: str,
    include_quantiles: bool,
    include_stats: bool,
    grain_source_types: Mapping[str, str] | None,
    fallback_grain_names: Sequence[str] = (),
    rendered_calculated: Mapping[str, str] | None = None,
    rendered_variants: Mapping[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Describe stored columns, in the build SELECT's order, without rendering SQL.

    Declared outputs and optional pNN companions come from the build SELECT's
    own planner (``aggregate_model_query``), so each defined column is a
    column the SELECT produces.
    """
    grain_types = grain_source_types or {}
    variant_cols = set(rendered_variants or ())
    calculated_cols = set(rendered_calculated or ())
    derived_cols = variant_cols | calculated_cols
    measure_by_name = {m.name: m for m in measures}
    measure_by_id = {m.id: m for m in measures if getattr(m, "id", None) is not None}
    definitions = [
        (name, grain_column_type(
            target_dialect, source_type=grain_types.get(name),
            source_dialect=source_dialect,
        ))
        for name in (layout.grain_physical_cols or fallback_grain_names)
    ]
    declared = set()
    for col in layout.measure_cols:
        measure = measure_by_id.get(col.measure_id, measure_by_name.get(col.measure_name))
        if col.physical_col_name not in derived_cols and is_optional_output(col, measure):
            continue
        declared.add(col.physical_col_name)
        if is_calculated(measure) or col.physical_col_name in calculated_cols:
            # Calculated results cross the connection as double precision.
            data_type = aggregate_result_type("calculated", target_dialect)
        else:
            data_type = aggregate_result_type(
                (col.aggregation_function or col.stat_type or "sum").lower(), target_dialect,
                source_type=col.source_data_type, source_dialect=source_dialect,
            )
        definitions.append((col.physical_col_name, data_type))
    definitions.append(("__row_count__count", aggregate_result_type("count", target_dialect)))
    build_quantiles = include_quantiles and exact_percentiles(source_dialect) == "any_target"
    definitions.extend(
        (physical, aggregate_result_type("percentile", target_dialect))
        for _measure_id, _ref, physical, _stat in built_quantile_columns(layout, measures, build_quantiles)
        if physical not in declared
    )
    if include_stats:
        derived_cols |= {
            col.physical_col_name
            for col in layout.measure_cols
            if is_calculated(measure_by_name.get(col.measure_name))
            or is_variant(measure_by_name.get(col.measure_name))
        }
        eligible = dispersion_measure_names(layout.measure_cols, skip_physical_cols=derived_cols)
        seen = set()
        for col in layout.measure_cols:
            if (
                col.stat_type == "calculated" or col.physical_col_name in derived_cols
                or col.measure_name not in eligible or col.measure_name in seen
            ):
                continue
            seen.add(col.measure_name)
            definitions.extend(
                (bound_ident(f"{col.measure_name}__{stat}"),
                 aggregate_result_type("percentile", target_dialect))
                for stat in STAT_TYPES
            )
    return definitions
