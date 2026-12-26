"""Carry governed measure identity through the projections that preserve it."""
from collections import Counter
from collections.abc import Mapping
from typing import Any

from sqlglot import exp, parse_one
from sqlglot.errors import ParseError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

from shared.aggregate_quantiles import is_quantile_agg_token
from shared.schemas.domains.dimensions_measures import LEGACY_DEFAULT_AGG_SYNONYMS
from src.ir.logical_query import BoundQuery, OutputMeasure, bound_dimension_names
from src.rewrite.bare_aggregate import is_bare_aggregate


_UNIT_PRESERVING_AGGREGATIONS = {"sum", "avg", "min", "max", "stddev_pop", "stddev_samp"}
_COUNT_AGGREGATIONS = {"count", "count_distinct"}


def _aggregation_unit(aggregation: str | None) -> str | None:
    token = (aggregation or "").strip().lower()
    token = LEGACY_DEFAULT_AGG_SYNONYMS.get(token, token)
    if token in _COUNT_AGGREGATIONS:
        return "count"
    if token in _UNIT_PRESERVING_AGGREGATIONS or is_quantile_agg_token(token):
        return "source"
    return None


def measure_metadata(
    measure, *, aggregation: str | None = None, source_value: bool = False,
) -> OutputMeasure | None:
    measure_id = getattr(measure, "id", None)
    if measure_id is None or getattr(measure, "is_invalid", False):
        return None
    fmt = getattr(measure, "format", None)
    if source_value or aggregation is not None:
        requested_unit = "source" if source_value else _aggregation_unit(aggregation)
        if requested_unit is None or requested_unit != _aggregation_unit(measure.default_agg):
            fmt = None
    return OutputMeasure(str(measure_id), measure.name, fmt)


def _projection_value(item: exp.Expression) -> exp.Expression:
    return (item.this if isinstance(item, exp.Alias) else item).unnest()


def bound_output_measures(bound: BoundQuery) -> dict[str, OutputMeasure] | None:
    """Read ordinary projection identity from each input's actual binding."""
    if getattr(bound, "deployed_shape", None) is None:
        return None
    query = bound.logical_query
    if query.has_complex_sql:
        return bound.source_evidence.output_measures
    if query.select_star:
        labels = Counter(field.name for field in (*bound.resolved_dimensions, *bound.resolved_measures))
        if any(count > 1 for count in labels.values()):
            return None
        return {
            measure.name: metadata
            for measure in bound.resolved_measures
            if (metadata := measure_metadata(measure, source_value=True)) is not None
        }
    if not bound.bare_measure_inputs and not bound.aggregate_measure_inputs:
        return {}

    projections = query.select_expressions
    dimension_names = bound_dimension_names(bound)
    output_names = [
        item.alias or (
            dimension_names.get(item.inner_column, item.inner_column)
            if item.classification == "passthrough" and not item.agg_function
            else item.inner_column
        )
        for item in projections
    ]
    labels = Counter(output_names)
    if any(count > 1 for label, count in labels.items() if label):
        return None
    detail_measure_ids = {
        dimension.id for dimension in bound.resolved_dimensions
        if getattr(dimension, "is_measure_as_dimension", False)
    }
    outputs = {}
    for item, output in zip(projections, output_names, strict=True):
        name = item.inner_column
        if not output or not name:
            continue
        bare = bound.bare_measure_inputs.get(name)
        aggregate = bound.aggregate_measure_inputs.get(name)
        if bare is None and aggregate is None:
            continue
        try:
            value = _projection_value(parse_one(item.raw_text, read="postgres"))
        except ParseError:
            return None
        # A bare projection uses the binder's column resolution, which can
        # differ from its measure-first aggregate resolution for the same name.
        is_column = isinstance(value, exp.Column)
        measure = bare if is_column else None
        if aggregate is not None and item.classification == "analytical" and (
            item.quantile_meta or is_bare_aggregate(value.sql(dialect="postgres"), require_column=True)
        ):
            measure = aggregate
        # An ordered-set percentile has a known unit even without a stat suffix.
        aggregation = (
            value.this.key
            if item.quantile_meta and isinstance(value, exp.WithinGroup)
            else item.agg_function
        )
        if (metadata := measure_metadata(
            measure,
            aggregation=aggregation,
            source_value=is_column and getattr(bare, "id", None) in detail_measure_ids,
        )) is not None:
            outputs[output] = metadata
    return outputs


def _projection_names(items: list[exp.Expression]) -> list[str]:
    return [
        item.output_name if isinstance(item, exp.Alias)
        or (isinstance(item, exp.Column) and not item.is_star) else ""
        for item in items
    ]


def _projection_items(
    select: exp.Select, *, dialect: str, input_names: list[str] | None = None,
) -> list[exp.Expression]:
    items = [normalize_identifiers(item.copy(), dialect=dialect) for item in select.expressions]
    # An outer star preserves every position, including unnamed expressions.
    # Use an unnamed placeholder so those slots carry no inferred identity.
    if not input_names:
        return items
    source = select.args.get("from_")
    if source is None or select.args.get("joins"):
        return items
    alias = normalize_identifiers(source.this.copy(), dialect=dialect).alias_or_name
    expanded = []
    for item in items:
        if (isinstance(item, exp.Star) and not any(item.args.values())) or (
            isinstance(item, exp.Column) and item.is_star
            and item.table == alias and not item.db and not item.catalog and not any(item.this.args.values())
        ):
            expanded.extend(exp.column(name, quoted=True) if name else exp.Null() for name in input_names)
        else:
            expanded.append(item)
    return expanded


def project_unchanged[Metadata](
    select: exp.Select, inputs: dict[str, Metadata], *, dialect: str,
    items: list[exp.Expression] | None = None,
) -> dict[str, Metadata] | None:
    """Project only unambiguous output columns of one input relation."""
    if items is None:
        items = _projection_items(select, dialect=dialect)
    labels = Counter(item.output_name for item in items if item.output_name)
    if any(count > 1 for count in labels.values()):
        return None
    source = select.args.get("from_")
    if source is None or select.args.get("joins"):
        return None
    normalized_source = normalize_identifiers(source.this.copy(), dialect=dialect).alias_or_name
    outputs = {}
    for item in items:
        value = _projection_value(item)
        if isinstance(value, exp.Star) or (isinstance(value, exp.Column) and value.is_star):
            return None
        if not isinstance(value, exp.Column) or not item.output_name:
            continue
        if value.table and value.table != normalized_source:
            continue
        if (metadata := inputs.get(value.name)) is not None:
            outputs[item.output_name] = metadata
    return outputs


def project_measures(
    select: exp.Select, measures: Mapping[str, Any], *, dialect: str,
) -> dict[str, OutputMeasure] | None:
    """Identify the outputs of a read over the model relation that are one measure:
    its own column, or one bare aggregate of it in the aggregate's unit."""
    def described(**unit) -> dict[str, OutputMeasure]:
        return {
            name: metadata for name, measure in measures.items()
            if (metadata := measure_metadata(measure, **unit)) is not None
        }

    items = _projection_items(select, dialect=dialect)
    outputs = project_unchanged(select, described(source_value=True), dialect=dialect, items=items)
    if outputs is None:
        return None
    for item in items:
        value = _projection_value(item)
        if not item.output_name or not is_bare_aggregate(value.sql(dialect="postgres"), require_column=True):
            continue
        # The aggregate reads the same input column as an unchanged projection does.
        column = exp.alias_(value.find(exp.Column).copy(), item.output_name, quoted=True)
        outputs |= project_unchanged(
            select, described(aggregation=value.sql_name()), dialect=dialect, items=[column],
        ) or {}
    return outputs


def carry_outer_projections[Metadata](
    tree: exp.Expression, inner: exp.Select, inputs: dict[str, Metadata] | None,
    *, dialect: str, completed: exp.Expression | None = None,
) -> dict[str, Metadata] | None:
    """Propagate the already-bound outputs through a chain of derived SELECTs."""
    current = inner
    items = _projection_items(completed if isinstance(completed, exp.Select) else inner, dialect=dialect)
    while current is not tree:
        if inputs is None:
            return None
        relation = current.parent
        if not isinstance(relation, exp.Subquery):
            return None
        source = relation.parent
        if not isinstance(source, exp.From) or not isinstance(source.parent, exp.Select):
            return None
        names = _projection_names(items)
        unknown_width = any(_projection_value(item).is_star for item in items)
        if relation.alias_column_names:
            aliases = normalize_identifiers(relation.args["alias"].copy(), dialect=dialect).columns
            # PostgreSQL renames the leading positions and retains trailing
            # labels. A star whose width is still unknown cannot be mapped.
            if len(aliases) > len(items) or unknown_width:
                return None
            exposed_names = [alias.name for alias in aliases] + names[len(aliases):]
            inner_counts = Counter(names)
            exposed_counts = Counter(exposed_names)
            inputs = {
                exposed: inputs[name]
                for name, exposed in zip(names, exposed_names, strict=True)
                if name in inputs and inner_counts[name] == exposed_counts[exposed] == 1
            }
            names = exposed_names
        current = source.parent
        items = _projection_items(current, dialect=dialect, input_names=None if unknown_width else names)
        inputs = project_unchanged(current, inputs, dialect=dialect, items=items)
    return inputs


def measures_for_result(
    outputs: dict[str, OutputMeasure] | None, columns: list[str],
) -> dict[str, OutputMeasure] | None:
    """Require the result to expose each bound output under its proven label."""
    labels = Counter(columns)
    if outputs is None or any(labels[name] != 1 for name in outputs):
        return None
    return outputs
