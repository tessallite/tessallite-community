"""Build-side aggregate SQL compiled by the query-router model path.

Aggregate materialisation must use the same semantic relation closure as a
model query.  This module owns only the small semantic query envelope; the
query-router owns binding, security, join planning, dialect rendering, and the
returned source SQL.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from sqlalchemy import select
from sqlglot import exp

from shared.aggregate_quantiles import (
    ROUTABLE_QUANTILE_PERCENTILES,
    aggregate_sql,
    is_quantile_agg_token,
    is_quantile_stat_type,
    quantile_suffix,
    quantile_suffix_to_fraction,
)
from shared.aggregate_stats import STAT_TYPES, is_stat_type
from shared.connector_qualify import safe_ident
from shared.db.models import Model
from shared.semantic.calculated_columns import (
    calculated_uses_percentile,
    is_calculated,
    render_calculated_model_expression,
)
from shared.semantic.grain_resolver import ResolvedAggregateLayout, bound_ident
from shared.semantic.numeric_scale import cast_for_agg
from shared.semantic.sql_nodes import call, fragment, number, render
from shared.semantic.variant_columns import is_variant, variant_stat_type
from shared.source_pool import session_tenant_id

logger = logging.getLogger(__name__)

_AGGREGATES = frozenset({"sum", "avg", "min", "max", "count"})


def _mint_service_token(tenant_id: str) -> str:
    """Preserve the build principal while calling the canonical token issuer."""
    from shared.auth.service_principal import (
        AGGREGATE_BUILD_PRINCIPAL, BUILD_SERVICE_ROLE, SCOPE_POCKET_REFRESH,
        create_service_access_token,
    )

    return create_service_access_token(
        principal=AGGREGATE_BUILD_PRINCIPAL, tenant_id=tenant_id, role=BUILD_SERVICE_ROLE,
        ttl_minutes=5, scopes=[SCOPE_POCKET_REFRESH],
    )


async def _compile_build_query(
    model_id: object, definition_sql: str, bearer_token: str, *, fact_group_id: str | None = None,
) -> dict:
    """Use the exact Named Query ``/explain`` compile seam, in canonical PostgreSQL.

    Bug-10330: the build SQL stays canonical until it is sent to a database; the
    materialisation plan translates it once with sqlglot (source or target). The
    router's source-dialect output was translated a second time and broke every
    non-PostgreSQL source (regression from 5ac7b21b3).
    """
    from shared.named_query.compilation import (
        NamedQueryRouteRefusedError,
        compile_named_query_sql,
    )

    # An aggregate build is Tessallite's own work, not a user query: it names
    # the source column of every measure, including explicitly hidden ones,
    # and the router binds them only for this internal identity (Bug-11708).
    try:
        return await compile_named_query_sql(
            model_id, definition_sql, bearer_token,
            canonical_sql=True, include_hidden=True, return_data=True,
            **({"fact_group_id": fact_group_id} if fact_group_id is not None else {}),
        )
    except NamedQueryRouteRefusedError as exc:
        if exc.route_type == "composite":
            raise ValueError(
                "An aggregate cannot be built from a composed request; build an "
                "aggregate for each governed operand query instead."
            ) from exc
        raise


@dataclass(frozen=True)
class CompiledAggregateModelQuery:
    """The semantic build request and the exact SQL returned by the router."""

    raw_query: str
    sql: str
    output_columns: tuple[str, ...]
    source_schema: dict | None = None
    key_checks: list[dict] | None = None


def _measure_by_id(measures: Sequence[Any]) -> dict[Any, Any]:
    return {
        getattr(measure, "id", None): measure
        for measure in measures
        if getattr(measure, "id", None) is not None
    }


def _measure_by_name(measures: Sequence[Any]) -> dict[str, Any]:
    return {
        str(getattr(measure, "name")): measure
        for measure in measures
        if getattr(measure, "name", None)
    }


def _measure_for(column: Any, by_id: Mapping[Any, Any], by_name: Mapping[str, Any]) -> Any:
    measure = by_id.get(getattr(column, "measure_id", None))
    return measure or by_name.get(str(getattr(column, "measure_name", "")))


def _semantic_ref(name: str) -> str:
    """A resolved catalogue or generated name, quoted exactly as stored: delimiter
    characters are part of the name, never authored quoting (Bug-17389)."""
    return safe_ident(str(name))


def _aggregate_sql(aggregate: str, ref: str) -> str:
    """``COUNT(DISTINCT ref)`` or ``<AGGREGATE>(ref)`` (Bug-5173: built as a node)."""
    if aggregate == "count_distinct":
        return render(exp.Count(this=exp.Distinct(expressions=[fragment(ref)])))
    return render(call(aggregate.upper(), fragment(ref)))


def _output_sql(expression: str, output_name: str) -> str:
    """``<expression> AS "output_name"``."""
    return render(exp.Alias(this=fragment(expression), alias=fragment(_semantic_ref(output_name))))


def _laid_out(statement: exp.Select) -> str:
    """The statement with one clause per line and one SELECT item per line.

    The submitted text keeps this layout; each clause and item is rendered
    from its node (sqlglot's pretty mode would re-indent multi-line items).
    """
    items = ",\n  ".join(render(item) for item in statement.expressions)
    clauses = [render(statement.args[key]) for key in ("from_", "where", "group") if statement.args.get(key)]
    return "\n".join(["SELECT", "  " + items, *clauses])


def _measure_ref(column: Any, measure: Any) -> str:
    """Return the selected measure's semantic identity on the model surface.

    Several plain measures can read one physical column, and a physical column
    name can equal another object's semantic name (Bug-10518, Bug-11623).  Every
    generated build expression therefore names the selected measure; the
    governed model compiler owns resolving it to its source expression.
    """
    return _semantic_ref(
        getattr(measure, "name", None) or getattr(column, "measure_name", "")
    )


def _plain_measure_expression(
    column: Any,
    measure: Any,
    source_numeric_types: Mapping[Any, str] | None,
    measure_catalog: Mapping[str, Any],
) -> str:
    """Return a model-surface expression, never a physical-table expression."""
    if measure is not None and is_variant(measure):
        # Variants are semantic expressions owned by the query-router: pass
        # the model name so the router expands the window/calendar expression
        # over the model surface.  Bug-10005: wrap it in the variant's stat
        # type (its default_agg, the value every variant column stores), as a
        # client writes ``AVG(variant) ... GROUP BY month``; a bare reference
        # beside aggregates fails the router's strict SQL GROUP BY check.
        ref = _semantic_ref(getattr(measure, "name", column.measure_name))
        aggregate = variant_stat_type(measure)
        if aggregate == "count_distinct" or aggregate in _AGGREGATES:
            return _aggregate_sql(aggregate, ref)
        return ref
    if measure is not None and is_calculated(measure):
        return render_calculated_model_expression(
            measure, ref_measures_by_name=dict(measure_catalog),
        )

    ref = _measure_ref(column, measure)

    aggregate = str(
        getattr(column, "aggregation_function", None)
        or getattr(column, "stat_type", None)
        or "sum"
    ).lower()
    if aggregate == "count_distinct":
        return _aggregate_sql(aggregate, ref)
    if is_quantile_agg_token(aggregate):
        # A pNN or median default: the measure's own ordered-set percentile.
        return aggregate_sql(aggregate, ref)
    if aggregate in _AGGREGATES:
        expression = _aggregate_sql(aggregate, ref)
        if measure is not None:
            expression = cast_for_agg(
                expression,
                aggregate,
                (source_numeric_types or {}).get(getattr(measure, "id", None)),
            )
        return expression
    # The layout resolver normally prevents this branch.  Keeping the fallback
    # deterministic is safer than silently changing a requested column into a
    # physical-source reference.
    return _aggregate_sql("sum", ref)


def optional_measure_stat_types(measure: Any) -> frozenset[str]:
    """Optional physical outputs of the existing plain SUM/AVG recipes."""
    if is_variant(measure) or is_calculated(measure):
        return frozenset()
    if str(getattr(measure, "default_agg", "") or "").lower() not in ("sum", "avg"):
        return frozenset()
    return frozenset(STAT_TYPES) | frozenset(
        quantile_suffix(percentile) for percentile in ROUTABLE_QUANTILE_PERCENTILES
    )


def is_optional_output(column: Any, measure: Any) -> bool:
    """Whether a layout column is an optional companion statistic.

    Decided by the column's purpose for its measure, not by its statistic
    type: a calculated measure's one column, and a plain measure's column for
    its own default aggregation (a pNN default included), are the measure's
    declared output. Only a pNN or dispersion column beside another declared
    aggregation is an optional companion.
    """
    from shared.schemas.domains.dimensions_measures import LEGACY_DEFAULT_AGG_SYNONYMS

    stat_type = str(getattr(column, "stat_type", "") or "").lower()
    if not (is_quantile_stat_type(stat_type) or is_stat_type(stat_type)):
        return False
    if measure is None:
        return True
    if is_calculated(measure):
        return False
    default_agg = str(getattr(measure, "default_agg", None) or "sum").lower()
    return stat_type != LEGACY_DEFAULT_AGG_SYNONYMS.get(default_agg, default_agg)


def requires_exact_percentile(measure: Any, measure_catalog: Sequence[Any]) -> bool:
    """Whether the measure's declared output is, or contains, an ordered-set percentile.

    Such an output is built only where the build computes the percentile
    exactly (``builds_quantile_columns``); elsewhere it is left out of the
    build and its metadata, and percentile queries use the source.
    """
    if measure is None or is_variant(measure):
        return False
    if is_calculated(measure):
        return calculated_uses_percentile(measure, _measure_by_name(measure_catalog))
    return is_quantile_agg_token(getattr(measure, "default_agg", None))


def _optional_quantile_columns(
    layout: ResolvedAggregateLayout,
    measures: Sequence[Any],
    include_quantiles: bool,
) -> list[tuple[Any, str, str, str]]:
    """The optional pNN companions: those a refresh layout already holds, or,
    for a first build, the routable set for each laid-out SUM/AVG measure."""
    if not include_quantiles:
        return []
    by_id = _measure_by_id(measures)
    by_name = _measure_by_name(measures)
    requested: list[tuple[Any, str, str, str]] = []
    for column in layout.measure_cols:
        stat_type = str(getattr(column, "stat_type", ""))
        measure = _measure_for(column, by_id, by_name)
        if is_quantile_stat_type(stat_type) and is_optional_output(column, measure):
            requested.append(
                (
                    column.measure_id,
                    _measure_ref(column, measure),
                    str(column.physical_col_name),
                    stat_type,
                )
            )
    if requested:
        return requested
    laid_out = {column.measure_id for column in layout.measure_cols}
    columns = []
    for measure in measures:
        if getattr(measure, "id", None) in laid_out and optional_measure_stat_types(measure):
            for percentile in ROUTABLE_QUANTILE_PERCENTILES:
                suffix = quantile_suffix(percentile)
                columns.append(
                    (
                        measure.id,
                        _measure_ref(None, measure),
                        bound_ident(f"{measure.name}__{suffix}"),
                        suffix,
                    )
                )
    return columns


def _unique_physical(columns: list[tuple[Any, str, str, str]]) -> list[tuple[Any, str, str, str]]:
    seen: set[str] = set()
    out: list[tuple[Any, str, str, str]] = []
    for column in columns:
        if column[2] in seen:
            continue
        seen.add(column[2])
        out.append(column)
    return out


def built_quantile_columns(
    layout: ResolvedAggregateLayout,
    measures: Sequence[Any],
    include_quantiles: bool,
) -> list[tuple[Any, str, str, str]]:
    """``(measure_id, source_ref, physical_col_name, stat_type)`` for every pNN
    column the aggregate build materialises: each measure's declared pNN
    output, then the optional companions, each group in build order.

    The one planner of quantile columns: the build SELECT, the refresh column
    definitions and the full refresh's ``AggregateColumn`` reconciliation all
    read it, so registered quantile columns are exactly the built ones
    (Bug-12322).
    """
    by_id = _measure_by_id(measures)
    by_name = _measure_by_name(measures)
    declared = []
    for column in layout.measure_cols:
        stat_type = str(getattr(column, "stat_type", ""))
        measure = _measure_for(column, by_id, by_name)
        if is_quantile_stat_type(stat_type) and not is_optional_output(column, measure):
            declared.append(
                (column.measure_id, _measure_ref(column, measure), str(column.physical_col_name), stat_type)
            )
    return _unique_physical(declared + _optional_quantile_columns(layout, measures, include_quantiles))


def _quantile_columns(
    layout: ResolvedAggregateLayout,
    measures: Sequence[Any],
    include_quantiles: bool,
) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for _measure_id, ref, output_name, stat_type in _unique_physical(
        _optional_quantile_columns(layout, measures, include_quantiles),
    ):
        # The statistic identity, never the (possibly shortened) physical name.
        fraction = quantile_suffix_to_fraction(stat_type)
        if fraction is None:
            raise ValueError(f"Unsupported aggregate quantile column {output_name!r}")
        out.append(
            (
                render(exp.WithinGroup(
                    this=exp.PercentileCont(this=number(format(fraction, "g"))),
                    expression=exp.Order(expressions=[exp.Ordered(this=fragment(ref))]),
                )),
                output_name,
            )
        )
    return out


def _stat_columns(
    layout: ResolvedAggregateLayout,
    measures: Sequence[Any],
    include_stats: bool,
) -> list[tuple[str, str]]:
    if not include_stats:
        return []
    from shared.aggregate_stats import stat_columns_for_layout

    by_name = _measure_by_name(measures)
    skip = {
        col.physical_col_name for col in layout.measure_cols
        if (measure := by_name.get(str(col.measure_name))) is None
        or is_variant(measure) or is_calculated(measure)
    }
    return [
        (expression, alias)
        for alias, expression in stat_columns_for_layout(
            layout, lambda col: _measure_ref(col, by_name.get(str(col.measure_name))),
            skip_physical_cols=skip,
        )
    ]


def build_aggregate_model_query(
    *,
    model_slug: str,
    layout: ResolvedAggregateLayout,
    measures: Sequence[Any],
    include_quantiles: bool = False,
    include_stats: bool = False,
    where_sql: str | None = None,
    source_numeric_types: Mapping[Any, str] | None = None,
    measure_catalog: Sequence[Any] | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Build the model-surface SQL submitted to ``/api/v1/explain``."""
    measure_by_id = _measure_by_id(measures)
    measure_by_name = _measure_by_name(measures)
    measure_catalog_by_name = _measure_by_name(measure_catalog or measures)
    select_parts: list[str] = []
    output_columns: list[str] = []

    group_by = [_semantic_ref(column.logical_name) for column in layout.grain_cols]
    for column in layout.grain_cols:
        output_name = str(column.physical_col_name)
        semantic_ref = _semantic_ref(column.logical_name)
        if output_name == str(column.logical_name):
            # A redundant alias makes the query-router treat the expression as
            # a physical projection and can suppress the dimension binder.  A
            # model-surface reference already has the required output name.
            select_parts.append(semantic_ref)
        else:
            select_parts.append(_output_sql(semantic_ref, output_name))
        output_columns.append(output_name)

    for column in layout.measure_cols:
        measure = _measure_for(column, measure_by_id, measure_by_name)
        if is_optional_output(column, measure):
            continue
        output_name = str(column.physical_col_name)
        select_parts.append(_output_sql(
            _plain_measure_expression(
                column,
                measure,
                source_numeric_types,
                measure_catalog_by_name,
            ),
            output_name,
        ))
        output_columns.append(output_name)

    row_count_name = "__row_count__count"
    select_parts.append(render(exp.Alias(
        this=exp.Count(this=exp.Star()), alias=fragment(_semantic_ref(row_count_name)),
    )))
    output_columns.append(row_count_name)

    for expression, output_name in _quantile_columns(
        layout, measures, include_quantiles,
    ):
        select_parts.append(_output_sql(expression, output_name))
        output_columns.append(output_name)
    for expression, output_name in _stat_columns(
        layout, measures, include_stats,
    ):
        select_parts.append(_output_sql(expression, output_name))
        output_columns.append(output_name)

    statement = exp.Select(expressions=[fragment(part) for part in select_parts]).from_(
        exp.Table(this=fragment(_semantic_ref(model_slug))),
    )
    if where_sql:
        statement.set("where", exp.Where(this=fragment(where_sql)))
    if group_by:
        statement.set("group", exp.Group(expressions=[fragment(ref) for ref in group_by]))
    return _laid_out(statement), tuple(output_columns)


async def compile_aggregate_model_query(
    *,
    db: Any,
    model_id: object,
    layout: ResolvedAggregateLayout,
    measures: Sequence[Any],
    model_slug: str | None = None,
    fact_group_id: str | None = None,
    tenant_id: str | None = None,
    include_quantiles: bool = False,
    include_stats: bool = False,
    where_sql: str | None = None,
    source_numeric_types: Mapping[Any, str] | None = None,
    measure_catalog: Sequence[Any] | None = None,
) -> CompiledAggregateModelQuery:
    """Compile one aggregate build through the router source dispatcher."""
    if not model_slug:
        result = await db.execute(select(Model.slug).where(Model.id == model_id))
        model_slug = result.scalar_one_or_none()
    if not model_slug:
        raise ValueError(f"Model {model_id} has no usable slug for aggregate build")

    resolved_tenant_id = tenant_id or session_tenant_id(db)
    if not resolved_tenant_id:
        raise ValueError(
            "Bug-8637 aggregate build requires a tenant-bound session for the "
            "query-router service token"
        )
    raw_query, output_columns = build_aggregate_model_query(
        model_slug=model_slug,
        layout=layout,
        measures=measures,
        include_quantiles=include_quantiles,
        include_stats=include_stats,
        where_sql=where_sql,
        source_numeric_types=source_numeric_types,
        measure_catalog=measure_catalog,
    )
    compiled = await _compile_build_query(
        model_id, raw_query, _mint_service_token(resolved_tenant_id),
        **({"fact_group_id": fact_group_id} if fact_group_id is not None else {}),
    )
    rewritten_query = compiled.get("rewritten_query")
    if not isinstance(rewritten_query, str) or not rewritten_query.strip():
        raise ValueError("Query router returned empty aggregate build SQL")
    logger.info(
        "[SOURCE_AUDIT] aggregate build model compile model_id=%s "
        "dispatcher=query-router endpoint=/api/v1/explain force_route=source",
        model_id,
    )
    return CompiledAggregateModelQuery(
        raw_query=raw_query,
        sql=rewritten_query,
        output_columns=output_columns,
        source_schema=compiled.get("materialization_source_schema"),
        key_checks=compiled.get("materialization_key_checks"),
    )
