"""Types and chart roles for projections the query router has already bound."""

from collections.abc import Iterable
from typing import Any, Literal

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError
from sqlalchemy.ext.asyncio import AsyncSession

from src.ir.logical_query import BoundQuery, bound_dimension_names
from src.parsing.sql_parser import _recognize_time_period_grain


ResultColumnRole = Literal["dimension", "measure"]


def execute_column_roles_and_period_types(
    bound: BoundQuery, columns: list[str],
) -> tuple[dict[str, ResultColumnRole], dict[str, str]]:
    """Describe proven output roles and the scalar families of bound period expressions."""
    query = bound.logical_query
    projections = query.select_expressions
    # Complex SQL and stars can introduce outputs outside this projection IR.
    if (
        query.has_complex_sql or query.select_star
        or len(projections) != len(columns) or len(set(columns)) != len(columns)
    ):
        return {}, {}

    dimensions = {field.name.casefold() for field in bound.resolved_dimensions}
    dimension_names = bound_dimension_names(bound)
    measures = {field.name.casefold() for field in bound.resolved_measures}
    time_grains = set(query.time_period_grains)
    roles: dict[str, ResultColumnRole] = {}
    period_types: dict[str, str] = {}
    for item, column in zip(projections, columns, strict=True):
        try:
            expression = parse_one(item.raw_text, read="postgres")
        except SqlglotError:
            return {}, {}
        while isinstance(expression, (exp.Alias, exp.Paren)):
            expression = expression.this

        bare = isinstance(expression, exp.Column)
        name = dimension_names.get(expression.name, expression.name) if bare else None
        expected = item.alias or name
        # Check the named positions before using the returned names for unnamed
        # aggregates. An unexpected rewrite or ambiguous alias leaves no proof.
        if expected is not None and expected != column:
            return {}, {}
        if name is not None:
            folded_name = name.casefold()
            if folded_name in dimensions:
                roles[column] = "dimension"
            elif folded_name in measures:
                roles[column] = "measure"
        elif item.classification == "analytical" or item.composable or (
            item.classification == "literal" and item.agg_function
        ):
            roles[column] = "measure"
        elif time_grains:
            period = _recognize_time_period_grain(expression)
            if period is not None and period in time_grains and period[1].casefold() in dimensions:
                roles[column] = "dimension"
                # EXTRACT produces a numeric member, even though its input is
                # temporal. DATE_TRUNC produces a date/time bucket.
                period_types[column] = "numeric" if isinstance(expression, exp.Extract) else "timestamp"
    return roles, period_types


async def bound_dimension_types(
    bound: Any, names: Iterable[str], db: AsyncSession,
) -> dict[str, str]:
    """The type of each named dimension, read by the rules of its own source.

    One declaration can mean different things: SQL Server's TIMESTAMP is a row
    version, not a point in time.
    """
    from shared.type_family import resolve_source_scalar_type
    from src.semantic.snapshot_resolver import deployed_table_connectors

    types = getattr(bound, "dim_type_by_name", None) or {}
    shape = getattr(bound, "deployed_shape", None)
    dimensions = getattr(bound, "resolved_dimensions_by_name", {})
    table_connectors = None
    result = {}
    for name in names:
        if not types.get(name):
            continue
        column_id = getattr(dimensions.get(name), "source_column_id", None)
        column = shape.columns_by_id.get(str(column_id)) if shape and column_id else None
        table_id = column.get("model_table_id") if column else None
        if table_id:
            if table_connectors is None:
                table_connectors = await deployed_table_connectors(db, bound.model.project_id, shape)
            result[name] = resolve_source_scalar_type(types[name], table_connectors.get(str(table_id)))
        else:
            result[name] = types[name]
    return result


async def _execute_dimension_types(
    bound: Any, columns: list[str], db: AsyncSession,
) -> dict[str, str]:
    """Resolve the types of direct, governed dimension projections for this result."""
    from collections import Counter

    from sqlglot import exp, parse_one
    from sqlglot.errors import ParseError

    types = getattr(bound, "dim_type_by_name", None) or {}
    if not types:
        return {}
    query = bound.logical_query
    returned_labels = Counter(columns)
    if query.has_complex_sql:
        outputs = bound.source_evidence.output_dimensions or {}
    elif not query.select_expressions and (
        query.select_star or query.protocol in {"headless", "plugin"}
    ):
        # A bare model star and structured requests have bound output inventories.
        outputs = {dimension.name: dimension.name for dimension in bound.resolved_dimensions}
    else:
        outputs = {}
        projections = query.select_expressions
        projection_labels = Counter(projection.alias or projection.inner_column for projection in projections)
        for projection in projections:
            name = projection.inner_column
            output = projection.alias or name
            if (projection.classification != "passthrough" or name not in types
                    or projection_labels[output] != 1 or returned_labels[output] != 1):
                continue
            # The IR also calls CAST/functions/arithmetic passthrough.
            try:
                expression = parse_one(projection.raw_text, read="postgres")
            except ParseError:
                continue
            if isinstance(expression, exp.Alias):
                expression = expression.this
            if isinstance(expression, exp.Column):
                outputs[output] = name

    outputs = {output: name for output, name in outputs.items() if returned_labels[output] == 1}
    resolved = await bound_dimension_types(bound, set(outputs.values()), db)
    return {output: resolved[name] for output, name in outputs.items() if name in resolved}
