"""Structured clients (Excel add-in, REST headless) on the composed execute path.

A request that names a composite measure, or whose measures sit in separate
FactGroups, is answered by the composition engine behind ``_handle_execute``
(the path JDBC and XMLA use). The add-in and headless handlers bind with the
ordinary single-group binder, so they hand such a request over here: it is
rendered as the equivalent semantic SQL and executed through ``_handle_execute``
with the caller's identity and Persona. There is no second composition path
(pinned fix rules 2 and 3); the handlers only reshape the answer.
"""
from __future__ import annotations


from dataclasses import replace
from typing import Any, Literal, Sequence

import sqlglot
from fastapi import HTTPException, status
from sqlglot import exp

from shared.schemas.measure_kinds import DEFAULT_AGGREGATION, default_aggregation, is_composite
from src.api.query_contracts import _composed_query_unsupported_detail
from src.api.query_contracts import ExecuteRequest, ExecuteResponse
from src.ir.logical_query import (
    DeployedSnapshotUnavailableError,
    LogicalFilter,
    LogicalQuery,
    UnsupportedComposedQueryError,
)
from src.semantic.snapshot_resolver import (
    resolve_ordinary_composite_measure_program,
    resolve_ordinary_separate_group_composition,
    scalar_total_has_composite,
)

#: default aggregation -> semantic SQL aggregate over the measure name. It must
#: cover every aggregation the composition engine supports (parity-tested).
_AGGREGATES = {
    "sum": "SUM", "avg": "AVG", "min": "MIN", "max": "MAX", "count": "COUNT",
    "count_distinct": "COUNT_DISTINCT",
}


async def needs_composition(db: Any, model_id: str, logical_query: LogicalQuery) -> bool:
    """True when the ordinary single-group path cannot answer this request.

    Bug-10450: an ungrouped total that includes a composite measure is answered
    by ``_handle_execute`` as independent totals; that entry's own classifier
    decides it, so the older resolver's refusal is never reached first.

    A structured request's text is JSON for the query history, cut at a length
    limit. It is not SQL, so the classifiers must not read it.
    """
    logical_query = replace(logical_query, raw_query="")
    try:
        return (
            await scalar_total_has_composite(model_id, db, logical_query)
            or await resolve_ordinary_composite_measure_program(model_id, db, logical_query) is not None
            or await resolve_ordinary_separate_group_composition(model_id, db, logical_query) is not None
        )
    except (DeployedSnapshotUnavailableError, UnsupportedComposedQueryError):
        # Only execute owns composition refusals, after binding the caller's measures.
        return True


def _column(name: str) -> exp.Column:
    return exp.column(name, quoted=True)


def _predicate(item: LogicalFilter) -> exp.Expression:
    column = _column(item.dimension_name)
    value = item.value
    operator = item.operator
    comparisons = {"eq": exp.EQ, "neq": exp.NEQ, "gt": exp.GT, "gte": exp.GTE, "lt": exp.LT, "lte": exp.LTE}
    if operator in comparisons:
        return comparisons[operator](this=column, expression=exp.convert(value))
    if operator in ("like", "not_like"):
        like: exp.Expression = exp.Like(this=column, expression=exp.convert(value))
        if item.like_escape is not None:
            like = exp.Escape(this=like, expression=exp.convert(item.like_escape))
        return like if operator == "like" else exp.Not(this=like)
    if operator in ("in", "not_in"):
        membership = column.isin(*[exp.convert(v) for v in (value or [])])
        return membership if operator == "in" else exp.Not(this=membership)
    if operator == "between":
        low, high = value
        return exp.Between(this=column, low=exp.convert(low), high=exp.convert(high))
    if operator in ("is_null", "is_not_null"):
        is_null = exp.Is(this=column, expression=exp.Null())
        return is_null if operator == "is_null" else exp.Not(this=is_null)
    raise UnsupportedComposedQueryError(
        f'The filter on "{item.dimension_name}" uses an operator ({operator}) that a combined '
        "answer does not support."
    )


def render_semantic_sql(
    *,
    model_slug: str,
    measures: Sequence[tuple[str, str]],
    dimensions: Sequence[str],
    filters: Sequence[LogicalFilter],
    order_by: Sequence[tuple[str, str]] = (),
    limit: int | None = None,
    offset: int | None = None,
) -> str:
    """The semantic SQL a JDBC client would send for the same structured request.

    ``measures`` pairs each name with its default aggregation; a composite measure
    uses ``sum`` (the parser recognises a measure by its aggregate).
    """
    projections: list[exp.Expression] = [_column(d) for d in dimensions]
    for name, aggregation in measures:
        function = _AGGREGATES.get(str(aggregation or "sum").lower())
        if function is None:
            raise UnsupportedComposedQueryError(
                f'The measure "{name}" uses an aggregation ({aggregation}) that cannot be '
                "combined with measures of other fact groups or with a composite measure. "
                "Ask for it in a separate query."
            )
        if function == "COUNT_DISTINCT":
            # Bug-10451: distinctness is an operator property, never widened to COUNT.
            aggregate: exp.Expression = exp.Count(
                this=exp.Distinct(expressions=[_column(name)]),
            )
        else:
            aggregate = exp.func(function, _column(name))
        projections.append(exp.alias_(aggregate, name, quoted=True))
    query = exp.select(*projections).from_(exp.Table(this=exp.to_identifier(model_slug, quoted=True)))
    for item in filters:
        query = query.where(_predicate(item))
    if dimensions:
        query = query.group_by(*[_column(d) for d in dimensions])
    for field, direction in order_by:
        query = query.order_by(exp.Ordered(this=_column(field), desc=str(direction).lower() == "desc"))
    if limit is not None:
        query = query.limit(limit)
    if offset:
        query = query.offset(offset)
    return query.sql(dialect="postgres")


async def execute_composed(
    db: Any,
    *,
    model: Any,
    shape: Any,
    persona_id: str | None,
    measures: Sequence[str],
    dimensions: Sequence[str],
    filters: Sequence[LogicalFilter],
    order_by: Sequence[tuple[str, str]],
    limit: int | None,
    offset: int | None,
    current_user: Any,
    client_kind: Literal["plugin", "headless"],
    fact_group_id: str | None = None,
    model_fact_groups: dict[str, str] | None = None,
    model_personas: dict[str, str] | None = None,
) -> tuple[ExecuteResponse, str | None]:
    """Return the governed answer and its resolved home-model persona ID."""
    import src.api.query_execution as query_execution
    from src.api.governed_query import bind_composition_fields
    from src.security import Principal
    from src.security.persona_gate import resolve_execution_persona

    model_id = str(model.id)
    persona = await resolve_execution_persona(
        db, current_user=current_user, model_id=model_id, requested_persona_id=persona_id,
    )
    aggregation = {
        str(m.name).casefold(): (
            DEFAULT_AGGREGATION if is_composite(m) else default_aggregation(m)
        )
        for m in getattr(shape, "measures", []) or []
    }
    try:
        raw_query = render_semantic_sql(
            model_slug=model.slug,
            measures=[(name, aggregation.get(name.casefold(), "sum")) for name in measures],
            dimensions=dimensions, filters=filters, order_by=order_by,
            # Bug-10450: an ungrouped total is one row; the adapters' cap+1 probe
            # LIMIT means nothing there and the independent-totals entry refuses it.
            limit=limit if dimensions else None, offset=offset,
        )
    except UnsupportedComposedQueryError as exc:
        # This refusal would otherwise disclose the default aggregation of a
        # field before _handle_execute has bound it for this persona.
        await bind_composition_fields(
            model, list(measures), db, persona=persona,
            alignment_names=list(dict.fromkeys([*dimensions, *(item.dimension_name for item in filters)])),
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_composed_query_unsupported_detail(exc),
        ) from exc
    sqlglot.parse_one(raw_query, read="postgres")
    principal = Principal.from_current_user(current_user)
    resolved_persona_id = str(persona.id) if persona is not None else None
    # Keep strict SQL parsing and attach the trusted structured-client origin.
    request = ExecuteRequest(
        model_id=model_id, raw_query=raw_query, protocol="jdbc",
        persona_id=persona_id,
        fact_group_id=fact_group_id, model_fact_groups=model_fact_groups,
        model_personas=model_personas,
    ).model_copy(update={"client_kind": client_kind})
    answer = await query_execution._handle_execute(
        request,
        db,
        user_identity=principal.user_identity,
        principal=principal,
        current_user=current_user,
        service_scope_verified=True,
        persona_id=resolved_persona_id,
        persona=persona,
        tenant_id=current_user.tenant_id,
    )
    return answer, resolved_persona_id


def composed_result_measures(shape: Any, columns: Sequence[str], measures: Sequence[str]) -> dict[str, Any]:
    """Describe the measures actually projected by the successful governed query."""
    published = {m.name.casefold(): m for m in getattr(shape, "measures", []) or []}
    selected = {name.casefold() for name in measures}
    return {
        name: published[name.casefold()]
        for name in columns
        if name.casefold() in selected and name.casefold() in published
    }
