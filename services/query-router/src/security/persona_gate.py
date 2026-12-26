"""Resolve the execution persona, prepare its binding scope and apply its defaults."""
from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy.exc import DBAPIError, DisconnectionError, TimeoutError as DatabaseTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth.middleware import CurrentUser
from shared.db.models import ModelColumn, Persona
from shared.security.persona_resolver import (
    load_persona_or_fail,
    persona_allowed_ids,
    persona_includes_hidden,
    resolve_effective_persona,
)

from shared.security.restricted_column_closure import ScopedColumns

from src.ir.logical_query import (
    BoundQuery,
    LogicalFilter,
    LogicalQuery,
    ScopedNamespaceBindingError,
    SemanticBindingError,
)

logger = logging.getLogger(__name__)


def require_single_relation_persona(persona_ids: Iterable[str | None]) -> None:
    if len(set(persona_ids)) > 1:
        raise SemanticBindingError("A statement cannot combine relations from different personas.")


# F-008-02: non-disclosing persona/CLS denial. A restricted-object 403 must be
# indistinguishable from an unknown-object 403 to the client — object name, tag
# name, and persona identity are an existence oracle (an analyst can prove that
# a hidden field such as ``salary`` exists). The generic contract below is what
# leaves the process; the specific object/tag/persona detail goes only to the
# server log for a privileged operator.
_PERSONA_DENY_ERROR_CODE = "OBJECT_NOT_AVAILABLE"
_PERSONA_DENY_MESSAGE = (
    "One or more requested objects are not available for this query. They may "
    "not exist or may not be accessible with your current access."
)


def persona_denied(
    *,
    object_kind: str,
    object_name: Any,
    persona: Persona | None,
    reason: str,
) -> HTTPException:
    """Build a non-disclosing 403 and log the (privileged) detail server-side."""
    logger.info(
        "[PERSONA_DENY] reason=%s kind=%s object=%r persona_id=%s persona=%r",
        reason, object_kind, object_name, getattr(persona, "id", None),
        getattr(persona, "name", None),
    )
    refusal = HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "error_code": _PERSONA_DENY_ERROR_CODE,
            "message": _PERSONA_DENY_MESSAGE,
        },
    )
    refusal.denied_object_name = object_name
    refusal.denied_object_kind = object_kind
    return refusal


# F-008-18: ``resolve_embed_persona`` was dead — the locked-persona path is
# enforced by ``resolve_effective_persona`` (persona_resolver), which all the
# execution/discover routes call via ``resolve_execution_persona`` below.


async def resolve_execution_persona(
    db: AsyncSession,
    *,
    current_user: CurrentUser,
    model_id: str,
    requested_persona_id: str | None,
    kpi_composite_home_model_id: uuid.UUID | None = None,
) -> Persona | None:
    """Resolve the effective persona for an execution request using
    the full audience enforcement matrix.

    Handles embed locked persona, privileged users, technical persona
    holders, single/multi assignment, and the live policy for unassigned users — same
    rules as model-service metadata endpoints.
    """
    # Bug-11203: the resolution below and the technical-entitlement check read
    # the same assignment/binding rows; the opt-in memo serves the second
    # read from the first within this request.
    from shared.security.persona_resolver import (
        has_platform_persona_choice,
        has_project_modeller_binding,
        holds_technical_persona,
        persona_read_memo,
    )
    from src.api._sql_disclosure import allow_source_error_text
    from src.api._simulate import SimulatedPersonaUser
    from src.params.named_list_resolver import record_named_list_caller

    model_uuid = uuid.UUID(model_id)
    with persona_read_memo():
        if isinstance(current_user, SimulatedPersonaUser) and not (
            await has_platform_persona_choice(db, current_user.actor, model_uuid)
            or await has_project_modeller_binding(db, current_user.actor, model_uuid)
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Simulating a persona requires a modeller binding for this model",
            )
        try:
            persona = await resolve_effective_persona(
                db,
                current_user=current_user,
                model_id=model_uuid,
                requested_persona_id=requested_persona_id,
                kpi_composite_home_model_id=kpi_composite_home_model_id,
            )
            may_read_source_errors = await holds_technical_persona(db, current_user, model_uuid)
        except (DBAPIError, DisconnectionError, DatabaseTimeoutError) as exc:
            allow_source_error_text(model_id, False)
            logger.exception("Technical persona lookup failed; refusing query")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error_code": "PERSONA_ASSIGNMENT_UNAVAILABLE",
                    "message": "Persona assignment could not be determined. Retry the request.",
                },
            ) from exc
        # The executing model owns the error text even when other models
        # participate in the same composed query.
        allow_source_error_text(model_id, may_read_source_errors)
        # A modeller of the model may also use its deployed draft named lists;
        # every other caller gets only eligible ones (Bug-15917).
        record_named_list_caller(model_uuid, current_user)
    return persona


async def load_persona(
    db: AsyncSession, *, model_id: str, persona_id: str
) -> Persona:
    """Load a persona and verify it belongs to the queried model."""
    try:
        pid = uuid.UUID(persona_id)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error_code": "PERSONA_INVALID",
                "message": f"Persona id is not a valid UUID: {persona_id!r}",
            },
        )
    try:
        return await load_persona_or_fail(db, pid, uuid.UUID(str(model_id)))
    except (HTTPException, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "PERSONA_NOT_FOUND",
                "message": f"Persona {persona_id} not found.",
            },
        ) from exc


def _ids_as_strings(values: Any) -> set[str]:
    if not values:
        return set()
    return {str(v) for v in values}


def _serving_shape(bound: BoundQuery | None, persona: Persona) -> Any | None:
    """The deployed snapshot the query was bound against (Bug-10564).

    The persona checks on hierarchy levels, measure backing columns and
    filter-only dimensions must read the same pinned shape the binder read,
    not live/draft rows: between a draft edit and a redeploy the live rows
    describe a model nobody is querying. Returns ``None`` only for a genuinely
    undeployed model, where live metadata is the authority (as in the binder).
    A deployed model whose bound query carries no shape is refused (fail
    closed): the binder already refuses that state, so reaching it here means
    the shape was lost, and live rows must not stand in for it.
    """
    shape = getattr(bound, "deployed_shape", None)
    if shape is not None:
        return shape
    model = getattr(bound, "model", None)
    if getattr(model, "deployed_version_id", None) is None:
        return None
    logger.warning(
        "[PERSONA_DENY] reason=deployed_shape_missing persona_id=%s model=%s",
        str(persona.id), getattr(model, "id", None),
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "error_code": _PERSONA_DENY_ERROR_CODE,
            "message": _PERSONA_DENY_MESSAGE,
        },
    )


async def _get_level_attribute_scope(
    db: AsyncSession, model_id: str, persona: Persona,
    shape: Any | None = None,
) -> tuple[set[str], set[str]] | None:
    """Attribute IDs of excluded and of included dimensions, for judging
    hierarchy levels against the dimension allow-list.

    When ``included_dimension_ids`` is populated, a hierarchy level whose key
    attribute backs an excluded dimension is hidden, and (Bug-10523) a level of
    a hierarchy the persona does not list explicitly is visible only when its
    key attribute backs an included dimension. Returns ``(excluded, included)``,
    or ``None`` when there is no dimension restriction.
    """
    from sqlalchemy import select
    from shared.db.models import Dimension

    allowed_dim_ids = _ids_as_strings(persona_allowed_ids(persona, "dimension"))
    if not allowed_dim_ids:
        return None
    if shape is not None and getattr(shape, "dimensions", None) is not None:
        # Bug-10564: the deployed snapshot's dimensions, not live draft rows.
        rows = [
            (d.id, getattr(d, "source_column_id", None),
             getattr(d, "user_defined_attribute_id", None))
            for d in shape.dimensions
        ]
    else:
        result = await db.execute(
            select(Dimension.id, Dimension.source_column_id, Dimension.user_defined_attribute_id)
            .where(Dimension.model_id == model_id)
        )
        rows = result.all()
    excluded: set[str] = set()
    included: set[str] = set()
    for dim_id, src_col_id, uda_id in rows:
        target = included if str(dim_id) in allowed_dim_ids else excluded
        if src_col_id is not None:
            target.add(str(src_col_id))
        if uda_id is not None:
            target.add(str(uda_id))
    return excluded, included


def _is_dimension_read(m: Any) -> bool:
    """Bug-10461: the binder binds a dimension read inside an aggregate
    (``COUNT(DISTINCT region)``, ``SUM(CASE WHEN region = ... END)``) as a
    query-only measure carrying the DIMENSION's id. It is a dimension read,
    not a modeled measure."""
    return getattr(m, "is_query_only", False) is True


def _referenced_dimension_names(bound: BoundQuery) -> list[str]:
    """Names of the dimensions a query reads outside its projection: WHERE
    filters (resolved and raw-WHERE) and ORDER BY. A SELECT alias in ORDER BY
    is the query's own output name, not a model field."""
    lq = bound.logical_query
    aliases = {str(a).lower() for a in (getattr(lq, "order_by_alias_names", None) or ())}
    names = [f.dimension_name for f in (getattr(bound, "resolved_filters", None) or [])]
    names += list(getattr(bound, "where_referenced_dimensions", None) or ())
    names += [
        n for n, _ in (getattr(lq, "order_by", None) or [])
        if str(n).lower() not in aliases
    ]
    return [str(n) for n in names if n]


def _is_field_free_projection(query: LogicalQuery) -> bool:
    """Whether the existing scope owner proves that raw SQL reads no fields."""
    if (
        getattr(query, "select_star", False)
        or getattr(query, "star_expanded", False)
        or getattr(query, "has_complex_sql", False)
    ):
        return False

    raw_query = (getattr(query, "raw_query", None) or "").strip()
    if raw_query:
        # The ordinary containment validator already handles literals,
        # COUNT(*), output aliases and nested scopes. Reuse it with an empty
        # vocabulary so this fast path is available only when the request has
        # no physical model-column reads.
        from src.semantic.binder import (
            SemanticBindingError,
            _validate_complex_sql_columns,
        )

        reads: set[str] = set()
        try:
            _validate_complex_sql_columns(query, None, set(), reads=reads)
        except SemanticBindingError:
            return False
        return not reads

    # Receipt-only callers can lack the source statement. Keep a conservative
    # metadata check for those requests rather than inferring from a partial
    # or empty projection.
    if (
        getattr(query, "requested_dimensions", None)
        or any(
            name != "__row_count"
            for name in (getattr(query, "requested_measures", None) or [])
        )
        or getattr(query, "filters", None)
        or getattr(query, "grain", None)
        or getattr(query, "order_by", None)
        or getattr(query, "having_raw", None)
        or getattr(query, "having_columns", None)
        or getattr(query, "has_unresolvable_where", False)
        or getattr(query, "has_unresolvable_order", False)
        or getattr(query, "has_function_grain", False)
        or getattr(query, "measure_filters", None)
        or getattr(query, "grouping_sets", None)
    ):
        return False
    expressions = list(getattr(query, "select_expressions", None) or [])
    if not expressions:
        return False
    for expression in expressions:
        if (
            getattr(expression, "inner_column", None) is not None
            or getattr(expression, "inner_aggregates", None)
        ):
            return False
    return True


def _referenced_dimensions(
    bound: BoundQuery, extra_by_name: dict[str, Any] | None,
) -> list[Any]:
    """Bug-10461: every dimension the query reads in a role other than the
    projection — inside an aggregate, in a filter, in ORDER BY. Each must pass
    the same dimension/hierarchy allow-list as a projected dimension.

    A name that resolves to no dimension is a measure (a row filter on a
    measure column) or a query alias; the binder already refused unknown
    names, so it is skipped here."""
    by_name: dict[str, Any] = {}
    for source in (extra_by_name or {}, getattr(bound, "resolved_dimensions_by_name", None) or {}):
        for k, v in source.items():
            by_name[str(k).lower()] = v
    for d in bound.resolved_dimensions:
        if getattr(d, "name", None):
            by_name.setdefault(str(d.name).lower(), d)
    by_id = {
        str(d.id): d for d in by_name.values() if getattr(d, "id", None) is not None
    }
    refs: list[Any] = []
    for m in bound.resolved_measures:
        if _is_dimension_read(m):
            refs.append(by_id.get(str(getattr(m, "id", None)), m))
    measure_names = {
        str(getattr(m, "name", "")).lower()
        for m in bound.resolved_measures if not _is_dimension_read(m)
    }
    for name in _referenced_dimension_names(bound):
        key = name.lower()
        if key in measure_names:
            continue
        d = by_name.get(key)
        if d is not None:
            refs.append(d)
    return refs


def ensure_measures_allowed(persona: Persona, measures: Any) -> None:
    """Refuse a requested measure outside the persona's measure allow-list.

    The one measure allow-list rule, used by ``enforce_persona`` for a bound
    query and by the composite-measure path (Lane 4), which is answered before
    binding. Synthetic measures (the binder's __row_count for COUNT(*)) carry
    no id and reference no modeled measure; the allow list does not gate them.
    A dimension read inside an aggregate (``_is_dimension_read``) is a
    dimension, gated by the dimension allow-list in ``enforce_persona``.
    """
    measure_allow = _ids_as_strings(persona_allowed_ids(persona, "measure"))
    if not measure_allow:
        return
    for m in measures:
        if getattr(m, "id", None) is None or _is_dimension_read(m):
            continue
        if str(m.id) not in measure_allow:
            raise persona_denied(
                object_kind="measure",
                object_name=getattr(m, "name", None),
                persona=persona,
                reason="measure_not_included",
            )


def enforce_persona(
    persona: Persona,
    bound: BoundQuery,
    excluded_level_attrs: set[str] | None = None,
    included_level_attrs: set[str] | None = None,
    referenced_dimensions_by_name: dict[str, Any] | None = None,
) -> None:
    """Reject or filter the bound query based on the persona's allow list.

    When the query uses ``SELECT *``, disallowed objects are silently
    removed from the resolved lists so BI tools that send ``SELECT *``
    get back only the persona-scoped columns instead of a hard 403.
    Explicitly requested objects that fall outside the allow list still
    raise 403 — the caller asked for something they cannot see.

    Advanced SQL (CTEs, subqueries, window functions) is not special here
    (constitution 1.3a): the narrowed surface is the persona's model, the
    statement binds over it, and the persona's default filters are row
    predicates of that model.
    """
    # Bug-9899 / audit row A13: a projection the SERVER expanded from a
    # ``SELECT *`` narrows here exactly as a star does. The DENY branches below
    # exist for a caller who named a field they may not see; nobody named these.
    # Before this, the Named Query serve path mirrored this whole narrowing a
    # SECOND time over snapshot rows, to keep an expanded star from hitting a
    # deny branch -- one gate re-implemented, and free to drift from it.
    is_star = bound.logical_query.select_star or getattr(
        bound.logical_query, "star_expanded", False,
    )

    measure_allow = _ids_as_strings(persona_allowed_ids(persona, "measure"))
    dimension_allow = _ids_as_strings(persona_allowed_ids(persona, "dimension"))
    hierarchy_allow = _ids_as_strings(persona_allowed_ids(persona, "hierarchy"))
    # Bug-10461: dimensions read inside an aggregate, in a filter or in ORDER BY.
    # They cannot be narrowed away like a star projection; a disallowed one
    # refuses the query.
    referenced_dims = _referenced_dimensions(bound, referenced_dimensions_by_name)

    if measure_allow:
        if is_star:
            before = len(bound.resolved_measures)
            bound.resolved_measures = [
                m for m in bound.resolved_measures
                if getattr(m, "id", None) is None
                or _is_dimension_read(m)
                or str(m.id) in measure_allow
            ]
            if len(bound.resolved_measures) != before:
                bound.persona_narrowed_star = True
        else:
            ensure_measures_allowed(persona, bound.resolved_measures)

        # Bug-9824: a measure predicate is a threshold oracle even when the
        # measure is not projected. It must be checked against the same
        # allow-list as selected measures; it cannot be narrowed away.
        for predicate in getattr(bound, "resolved_measure_filters", None) or []:
            predicate_measure = getattr(predicate, "measure", None)
            if (
                predicate_measure is None
                or getattr(predicate_measure, "id", None) is None
                or str(predicate_measure.id) not in measure_allow
            ):
                raise persona_denied(
                    object_kind="measure",
                    object_name=getattr(predicate, "measure_name", None),
                    persona=persona,
                    reason="measure_predicate_not_included",
                )

        # F-008-01: the binder wraps a non-aggregated measure as a virtual
        # dimension (``is_measure_as_dimension``). That path never hits
        # ``resolved_measures``, so the measure allow-list gates it here, by
        # the measure's own id.
        #
        # A real dimension is judged by the dimension list and by column
        # security only. It is never refused because a measure outside the
        # persona's list reads the same source column: that would decide the
        # persona's model from a field the persona does not have.
        def _hidden_measure_surface(d: Any) -> bool:
            return (
                getattr(d, "is_measure_as_dimension", False) is True
                and str(getattr(d, "id", "")) not in measure_allow
            )

        if is_star:
            before = len(bound.resolved_dimensions)
            bound.resolved_dimensions = [
                d for d in bound.resolved_dimensions
                if not _hidden_measure_surface(d)
            ]
            if len(bound.resolved_dimensions) != before:
                bound.persona_narrowed_star = True
        else:
            for d in bound.resolved_dimensions:
                if _hidden_measure_surface(d):
                    raise persona_denied(
                        object_kind="measure",
                        object_name=getattr(d, "name", None),
                        persona=persona,
                        reason="measure_as_dimension_not_included",
                    )

    if dimension_allow:
        def _measure_column(d: Any) -> bool:
            # A measure's own value read as a plain column (the detail rows of
            # a drill-through, a row listing) is a measure: it binds over the
            # persona's measures, and the measure list above is what governs
            # it, in a named projection and in a star alike. It carries the
            # measure's id, which is never in a dimension list, so the
            # dimension list does not judge it.
            return getattr(d, "is_measure_as_dimension", False) is True

        def _dim_allowed(d: Any) -> bool:
            if str(d.id) in dimension_allow:
                return True
            src = getattr(d, "source_column_id", None)
            uda = getattr(d, "user_defined_attribute_id", None)
            attrs = {str(a) for a in (src, uda) if a is not None}
            hid = getattr(d, "hierarchy_id", None)
            if hid is not None:
                if excluded_level_attrs is not None and attrs & excluded_level_attrs:
                    return False
                if hierarchy_allow:
                    return str(hid) in hierarchy_allow
                # Bug-10523: the dimension allow-list governs hierarchy levels
                # too. With no hierarchy listed, a level is visible only when
                # its key attribute backs an included dimension (the web UI's
                # visible set); an explicitly listed hierarchy grants its
                # levels above.
                return bool(attrs & (included_level_attrs or set()))
            if getattr(d, "id", None) is None and attrs:
                if excluded_level_attrs is not None and attrs & excluded_level_attrs:
                    return False
                return bool(attrs & (included_level_attrs or set()))
            return False

        if is_star:
            before = len(bound.resolved_dimensions)
            bound.resolved_dimensions = [
                d for d in bound.resolved_dimensions
                if _measure_column(d) or _dim_allowed(d)
            ]
            if len(bound.resolved_dimensions) != before:
                bound.persona_narrowed_star = True
        else:
            for d in bound.resolved_dimensions:
                if not _measure_column(d) and not _dim_allowed(d):
                    raise persona_denied(
                        object_kind="dimension",
                        object_name=d.name,
                        persona=persona,
                        reason="dimension_not_included",
                    )
        for d in referenced_dims:
            if not _measure_column(d) and not _dim_allowed(d):
                raise persona_denied(
                    object_kind="dimension",
                    object_name=getattr(d, "name", None),
                    persona=persona,
                    reason="referenced_dimension_not_included",
                )
    if hierarchy_allow:
        for d in referenced_dims:
            hid = getattr(d, "hierarchy_id", None)
            if hid is not None and str(hid) not in hierarchy_allow:
                raise persona_denied(
                    object_kind="hierarchy",
                    object_name=getattr(d, "name", None),
                    persona=persona,
                    reason="referenced_hierarchy_not_included",
                )
        if is_star:
            before = len(bound.resolved_dimensions)
            bound.resolved_dimensions = [
                d for d in bound.resolved_dimensions
                if not (
                    (hid := getattr(d, "hierarchy_id", None)) is not None
                    and str(hid) not in hierarchy_allow
                )
            ]
            if len(bound.resolved_dimensions) != before:
                bound.persona_narrowed_star = True
        else:
            for d in bound.resolved_dimensions:
                hid = getattr(d, "hierarchy_id", None)
                if hid is None:
                    continue
                if str(hid) not in hierarchy_allow:
                    raise persona_denied(
                        object_kind="hierarchy",
                        object_name=d.name,
                        persona=persona,
                        reason="hierarchy_not_included",
                    )

    # Bug-9899 (M-2 parity): star narrowing that removes EVERY field must
    # refuse, not hand the pipeline an empty projection. The column-level
    # security gate has had this guard since Bug-809 (router.py, the
    # star-fully-restricted shape); the allow-list gate did not, and the Named
    # Query serve path compensated with its own copy of the narrowing plus its
    # own 403. With the narrowing consolidated here, the refusal belongs here
    # too — same typed, non-disclosing shape as the CLS one.
    if (
        is_star
        and getattr(bound, "persona_narrowed_star", False)
        and not bound.resolved_measures
        and not bound.resolved_dimensions
    ):
        logger.info(
            "[PERSONA_DENY] reason=star_narrowed_to_nothing persona_id=%s",
            str(persona.id),
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": _PERSONA_DENY_ERROR_CODE,
                "message": (
                    "No columns are available to return for this query "
                    "with your current access."
                ),
            },
        )


async def enforce_persona_gate(
    db: AsyncSession,
    *,
    persona: Persona,
    model_id: str,
    bound: BoundQuery,
) -> None:
    """Apply persona allow-list enforcement with hierarchy-level checks.

    Computes the excluded and included hierarchy-level attribute IDs from the
    dimension allow-list, then delegates to ``enforce_persona``.
    """
    # Bug-10564: every lookup below reads the deployed snapshot the query was
    # bound against; live rows only for a genuinely undeployed model.
    shape = (
        _serving_shape(bound, persona)
        if (
            persona_allowed_ids(persona, "dimension")
            or persona_allowed_ids(persona, "measure")
            or persona_allowed_ids(persona, "hierarchy")
        )
        else None
    )
    try:
        level_scope = await _get_level_attribute_scope(db, model_id, persona, shape)
        referenced = await _get_unlisted_referenced_dimensions(
            db, model_id, persona, bound, shape,
        )
    except (DBAPIError, DisconnectionError, DatabaseTimeoutError) as exc:
        logger.exception("Persona metadata lookup failed; refusing query")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "error_code": "PERSONA_ASSIGNMENT_UNAVAILABLE",
                "message": "Persona assignment could not be determined. Retry the request.",
            },
        ) from exc
    excluded, included = level_scope if level_scope is not None else (None, None)
    enforce_persona(
        persona,
        bound,
        excluded_level_attrs=excluded,
        included_level_attrs=included,
        referenced_dimensions_by_name=referenced,
    )


async def bind_optional_caption(
    bound: BoundQuery, dimension: Any, db: AsyncSession, *, persona: Persona | None,
) -> Any | None:
    """Project a declared display column from the namespace of the bound key."""
    column_id = dimension.source_column_id
    available = getattr(bound, "persona_display_surface", None)
    if available is not None:
        if str(column_id) not in available:
            return None
    elif persona is not None:
        return None
    columns = getattr(getattr(bound, "deployed_shape", None), "columns_by_id", None)
    if columns:
        return dimension if str(column_id) in columns or column_id in columns else None
    model_id = getattr(getattr(bound, "model", None), "id", None)
    if model_id is None:
        return None
    from sqlalchemy import select
    from shared.db.models import ModelTable

    found = await db.scalar(
        select(ModelColumn.id)
        .join(ModelTable, ModelColumn.model_table_id == ModelTable.id)
        .where(ModelColumn.id == column_id, ModelTable.model_id == model_id)
    )
    return dimension if found is not None else None


async def bind_query_with_persona_surface(
    query: LogicalQuery,
    db: AsyncSession,
    *,
    persona: Persona | None = None,
    persona_id: str | None = None,
    include_hidden: bool = False,
    defer_fact_group_selection: bool = False,
    preparation_memo: dict[Any, Any] | None = None,
) -> BoundQuery:
    """Bind user names only after the existing persona and CLS owners narrow a surface.

    The internal star is bound first against the deployed snapshot. Its
    ``deployed_shape`` and model object are then reused by the actual bind, so
    the namespace and private policy backing cannot drift across deployments.

    Hidden fields are bound only when the persona's scope includes them
    (``persona_includes_hidden``) or an internal namespace probe asks with
    ``include_hidden=True``; user-query callers never pass a request flag, so
    an explicitly hidden field named in a query is refused (Bug-11708).
    """
    from src.semantic.binder import bind_query_to_model

    if persona is None and persona_id:
        persona = await load_persona(db, model_id=query.model_id, persona_id=persona_id)
    include_hidden = include_hidden or persona_includes_hidden(persona)
    requested_group = getattr(query, "requested_fact_group_hint", None)
    if persona is None and requested_group is None:
        return await bind_query_to_model(
            query, db, include_hidden=include_hidden,
            defer_fact_group_selection=defer_fact_group_selection,
        )

    # Keep only the original shape facts that the existing owners must reject
    # (notably complex SQL); user expressions and field names are absent from
    # this internal probe.
    field_free_projection = _is_field_free_projection(query)
    surface_query = replace(
        query,
        raw_query="",
        from_tables=[],
        cte_aliases=[],
        requested_measures=[],
        requested_dimensions=[],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        # A value-only request such as COUNT(*) does not need a model star.
        # Preparing an empty surface lets the regular scoped validator prove
        # that no hidden model field is read without treating the field-free
        # output as a request for every CLS-restricted column.
        select_star=not field_free_projection,
        star_expanded=False,
        select_expressions=[],
        has_complex_sql=False,
        syntax_warnings=[],
        having_raw=None,
        having_columns=[],
        has_unresolvable_where=False,
        has_unresolvable_order=False,
        order_by_alias_names=set(),
        has_distinct=False,
        has_function_grain=False,
        has_window_functions=False,
        has_window_aggregate=False,
        drill_join_path_ids=[],
        expression_occurrences=[],
        time_period_grains=[],
        measure_filters=[],
        grouping_sets=None,
        ungrouped_bare_columns=[],
        group_by_gate_deferred=False,
        explicit_empty_grouping=False,
        resolved_parameters={},
    )
    # Bug-11106: a catalogue build binds hundreds of candidates over the same
    # pinned model. Reuse only the private, PRE-POLICY metadata preparation in
    # its existing request-local memo. Copy it before narrowing; every probe
    # still runs the persona and CLS owners below and binds its own query.
    # Including the DB identity prevents reuse across tenant sessions.
    metadata_key = (
        "persona_binding_metadata", id(db), str(query.model_id),
        str(getattr(persona, "id", "")), field_free_projection,
    )
    prepared = (
        preparation_memo.get(metadata_key)
        if preparation_memo is not None else None
    )
    if prepared is None:
        prepared = await bind_query_to_model(
            surface_query, db, include_hidden=True,
            defer_fact_group_selection=True,
        )
        if preparation_memo is not None:
            preparation_memo[metadata_key] = prepared
    surface = prepared if preparation_memo is None else replace(
        prepared,
        logical_query=replace(prepared.logical_query),
        resolved_measures=list(prepared.resolved_measures),
        resolved_dimensions=list(prepared.resolved_dimensions),
    )
    from src.rewrite.model_scope import completed_model_derivation

    completed = completed_model_derivation(query, surface.model)
    if completed is not None and _is_field_free_projection(completed[2]):
        field_free_projection = True
        surface.logical_query.select_star = False
        surface.resolved_measures = []
        surface.resolved_dimensions = []

    # Hierarchy levels are bindable semantic dimensions even though a normal
    # SELECT * does not project their virtual names. Put them through the same
    # star narrowing owners so the later explicit lookup sees only allowed ids.
    if not field_free_projection:
        dimensions_by_id = {
            str(getattr(d, "id")): d for d in surface.resolved_dimensions
            if getattr(d, "id", None) is not None
        }
        for dimension in (surface.resolved_dimensions_by_name or {}).values():
            if getattr(dimension, "hierarchy_id", None) is not None:
                dimension_id = getattr(dimension, "id", None)
                if dimension_id is not None:
                    dimensions_by_id.setdefault(str(dimension_id), dimension)
        display_candidates: list[Any] = []
        for hierarchy in getattr(surface.deployed_shape, "hierarchy_rows", None) or []:
            if not isinstance(hierarchy, dict):
                continue
            hid = hierarchy.get("id")
            for level in hierarchy.get("levels") or []:
                if not isinstance(level, dict):
                    continue
                for attribute in level.get("attributes") or []:
                    if (
                        not isinstance(attribute, dict)
                        or attribute.get("role") != "display"
                        or attribute.get("attribute_source") != "physical_column"
                        or attribute.get("attribute_id") is None
                    ):
                        continue
                    display_candidates.append(
                        SimpleNamespace(
                            id=None,
                            name=f"__hdisplay_{level.get('id')}_{attribute.get('attribute_id')}",
                            hierarchy_id=hid,
                            source_column_id=attribute.get("attribute_id"),
                            user_defined_attribute_id=None,
                            measure_type=None,
                            variant_of_measure_id=None,
                            calc_expression=None,
                            is_invalid=False,
                            is_hierarchy_display=True,
                        )
                    )
        surface.resolved_dimensions = list(dimensions_by_id.values()) + display_candidates

        # Bug-11218 (GR2-04): a composite measure has no column of this
        # model's rows, so the physical SELECT * listing excludes it
        # (Bug-11193). It is still a bindable semantic field: the probe must
        # carry it so the persona owner below can allow or deny it — exactly
        # like the hierarchy levels above. Removed before narrowing, a
        # composite could never be re-allowed, and an explicit request for it
        # failed for a persona that permits it. The physical star listing is
        # unchanged.
        from shared.schemas.measure_kinds import is_composite

        measures_by_id = {
            str(getattr(m, "id")): m for m in surface.resolved_measures
            if getattr(m, "id", None) is not None
        }
        for candidate in getattr(surface.deployed_shape, "measures", None) or []:
            if not (
                is_composite(candidate)
                or getattr(candidate, "cross_model_source_measure_id", None) is not None
            ):
                continue
            candidate_id = getattr(candidate, "id", None)
            if candidate_id is not None:
                measures_by_id.setdefault(str(candidate_id), candidate)
        surface.resolved_measures = list(measures_by_id.values())

    if requested_group is not None:
        from src.semantic.fact_group_selection import fact_group_binding_surface

        surface = fact_group_binding_surface(surface, requested_group)
    if persona is not None:
        await enforce_persona_gate(
            db, persona=persona, model_id=query.model_id, bound=surface,
        )
    cls = await _apply_column_security(surface, persona, db)
    display_surface_dims = [
        d for d in surface.resolved_dimensions
        if getattr(d, "is_hierarchy_display", False)
    ]
    if display_surface_dims:
        surface.resolved_dimensions = [
            d for d in surface.resolved_dimensions
            if not getattr(d, "is_hierarchy_display", False)
        ]
    if (
        not field_free_projection
        and (query.select_star or getattr(query, "star_expanded", False))
        and surface.persona_narrowed_star
        and not surface.resolved_measures
        and not surface.resolved_dimensions
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": _PERSONA_DENY_ERROR_CODE,
                "message": "No columns are available to return for this query with your current access.",
            },
        )
    if field_free_projection:
        # The actual bind must validate all original clauses against this empty
        # namespace. In particular, raw OR/function predicates cannot use the
        # field-free projection exception to read a model column.
        surface.persona_narrowed_star = True
    try:
        bound = await bind_query_to_model(
            query,
            db,
            include_hidden=include_hidden,
            defer_fact_group_selection=defer_fact_group_selection,
            binding_surface=surface,
        )
        # Bug-10929 / Bug-13076: the dates and period levels a measure works
        # from are columns of the scoped model: every model column column
        # security leaves, and every user-defined attribute that reads none of
        # the withheld columns. Allow-lists withhold no column. None when no
        # column is withheld.
        bound.persona_date_surface = (
            frozenset(
                str(column_id)
                for column_id in (getattr(surface.deployed_shape, "columns_by_id", None) or {})
                if str(column_id) not in cls.withheld
            ) | frozenset(
                attribute_id
                for attribute_id in cls.calculated_field_columns
                if cls.allows_attribute(attribute_id)
            )
            if cls is not None else None
        )
        bound.persona_display_surface = frozenset(
            str(backing)
            for dimension in (*surface.resolved_dimensions, *display_surface_dims)
            for backing in (
                getattr(dimension, "source_column_id", None),
                getattr(dimension, "user_defined_attribute_id", None),
            )
            if backing is not None
        )
        # The dimensions of the same narrowed surface, by id: field
        # compatibility suggests alternatives from these and from nothing else.
        bound.persona_dimension_surface = frozenset(
            str(dimension.id)
            for dimension in surface.resolved_dimensions
            if getattr(dimension, "id", None) is not None
        )
        return bound
    except ScopedNamespaceBindingError as exc:
        # A pocket definition is a restricted SELECT * with simple WHERE and
        # ORDER BY fields. Keep the referenced names on the internal refusal
        # so its signed refresh can retire a definition that no longer binds.
        # The public persona refusal remains non-disclosing.
        referenced_names = {
            str(item.dimension_name) for item in (query.filters or [])
            if item.dimension_name
        }
        referenced_names.update(
            str(name) for name, _direction in (query.order_by or []) if name
        )
        referenced = sorted(referenced_names)
        raise persona_denied(
            object_kind="column",
            object_name=", ".join(referenced) if referenced else None,
            persona=persona,
            reason="not_in_persona_surface",
        ) from exc


async def _apply_column_security(
    surface: BoundQuery, persona: Persona | None, db: AsyncSession,
) -> ScopedColumns | None:
    from src.routing.router import _persona_restricted_column_ids

    withheld = await _persona_restricted_column_ids(persona, db)
    if not withheld:
        return None

    # The probe is already pinned. Read dependency definitions from its
    # deployed model, including measures outside the persona allow-list.
    shape = surface.deployed_shape
    attribute_columns: dict[str, set[str]] = {
        str(row["id"]): set()
        for row in (getattr(shape, "user_defined_attribute_rows", None) or ())
        if row.get("id") is not None
    }
    for row in (getattr(shape, "uda_column_ref_rows", None) or ()):
        if row.get("attribute_id") is not None:
            attribute_columns.setdefault(str(row["attribute_id"]), set()).add(str(row["column_id"]))
    cls = ScopedColumns(
        withheld, getattr(shape, "measures", None) or (),
        calculated_field_columns=attribute_columns,
        columns=(getattr(shape, "columns_by_id", None) or {}).values(),
    )
    surface.resolved_measures = [field for field in surface.resolved_measures if cls.allows(field)]
    surface.resolved_dimensions = [field for field in surface.resolved_dimensions if cls.allows(field)]
    surface.persona_withheld_columns = cls.withheld
    surface.persona_narrowed_star = True
    return cls


async def _get_unlisted_referenced_dimensions(
    db: AsyncSession, model_id: str, persona: Persona, bound: BoundQuery,
    shape: Any | None = None,
) -> dict[str, Any]:
    """Bug-10461: dimensions a filter or ORDER BY names that the bound query's
    visible dimension map does not carry (a hidden dimension is valid in a
    WHERE). Looked up by name so the allow-list can judge them by id.

    Only needed when the persona has a dimension or hierarchy allow-list.
    Lookup failure refuses the query (as Bug-9260) instead of skipping the
    check.
    """
    if not (persona_allowed_ids(persona, "dimension") or persona_allowed_ids(persona, "hierarchy")):
        return {}
    known = {
        str(k).lower()
        for k in (getattr(bound, "resolved_dimensions_by_name", None) or {})
    }
    names = {
        n.lower() for n in _referenced_dimension_names(bound)
        if n.lower() not in known
    }
    if not names:
        return {}
    if shape is not None:
        # Bug-10564: look the names up in the deployed snapshot.
        return {
            str(d.name).lower(): d for d in shape.dimensions
            if getattr(d, "name", None) and str(d.name).lower() in names
        }
    from sqlalchemy import func, select
    from shared.db.models import Dimension

    result = await db.execute(
        select(Dimension).where(
            Dimension.model_id == model_id,
            func.lower(Dimension.name).in_(sorted(names)),
        )
    )
    return {str(d.name).lower(): d for d in result.scalars().all()}


async def apply_persona_gate(
    db: AsyncSession,
    *,
    model_id: str,
    persona_id: Optional[str],
    bound: BoundQuery,
) -> Optional[Persona]:
    """Convenience wrapper used by the route handlers.

    Returns ``None`` when no persona was resolved from the catalog, or the
    loaded Persona ORM row when the gate passed.
    """
    if not persona_id:
        return None
    persona = await load_persona(
        db, model_id=model_id, persona_id=persona_id
    )
    await enforce_persona_gate(db, persona=persona, model_id=model_id, bound=bound)
    return persona


# F-008-16: single source of truth shared with the model-service save-time
# validator, so the operators the gate honours and the operators the editor
# may persist can never drift apart.
from shared.schemas.domains.aggregates_security import persona_filter_value_is_valid


def merge_default_filters(persona: Persona, bound: BoundQuery) -> list[str]:
    """Append the persona's default_filters into the bound query's WHERE.

    F-008-01 — MANDATORY, non-overridable security scope. A persona default
    filter is a security predicate, not a UX default. The persona default is
    ALWAYS appended, even when the caller already filters the same dimension.
    Both filters flow to the rewriter's ``_render_where`` and are AND-composed,
    so a user assigned to EMEA who requests APAC gets ``Region = 'EMEA' AND
    Region = 'APAC'`` (empty result) — they can NARROW within their scope but
    can never replace or escape it. The prior "user filter wins, skip the
    persona default" behaviour let an EMEA user read APAC rows (row-scope
    authorization failure).

    Supported value shapes per dimension:
      * scalar  -> eq
      * list    -> in
      * dict    -> first key/value treated as ``{operator: value}``
        (must be one of the supported operators).

    Returns the list of dimension names that were merged, so the caller
    can surface them in trace/audit if useful.
    """
    defaults = persona.default_filters or {}
    if not defaults:
        return []
    from src.semantic.snapshot_resolver import _shape_row_value

    # Resolve against the pinned private namespace, including dimensions whose
    # values the persona cannot project. A live edit cannot retarget this query.
    dimension_keys = [key for key in defaults if not key.startswith("@")]
    if not dimension_keys:
        return []
    shape = _serving_shape(bound, persona)
    dimensions_by_id = {
        str(_shape_row_value(dimension, "id")): dimension
        for dimension in getattr(shape, "dimensions", ())
    }
    merged: list[LogicalFilter] = []
    for key in dimension_keys:
        raw = defaults[key]
        dimension = dimensions_by_id.get(key)
        dim_name = _shape_row_value(dimension, "name") if dimension is not None else None
        if not dim_name:
            raise PersonaDefaultFilterInvalid(persona, key, reason="unknown_dimension")
        operator, value = _coerce_filter(raw)
        if operator is None:
            # Bug-9261 [FAIL CLOSED]: a default filter the gate cannot read
            # is a security predicate that would NOT be applied. Skipping it
            # served the persona MORE rows than its definition allows. The
            # API validates operators at save time, but a legacy row or a
            # bundle that bypassed that check still reaches this merge, so
            # refuse the query and log the filter key for an operator.
            raise PersonaDefaultFilterInvalid(persona, dim_name, reason="invalid_value")
        # F-008-01: append unconditionally (mandatory AND). A user filter on the
        # same dimension is NOT allowed to suppress the persona's default — the
        # two AND together at render time, so the persona scope is inescapable.
        merged.append(
            LogicalFilter(
                dimension_name=dim_name,
                operator=operator,
                value=value,
                mandatory=True,
            )
        )
    bound.resolved_filters.extend(merged)
    return [item.dimension_name for item in merged]


class PersonaDefaultFilterInvalid(HTTPException):
    """Refuse a query whose mandatory persona filter cannot be applied."""

    error_code = "PERSONA_DEFAULT_FILTER_INVALID"

    def __init__(self, persona: Persona, dim_name: str, *, reason: str) -> None:
        logger.warning(
            "[PERSONA_DENY] reason=default_filter_invalid cause=%s persona_id=%s "
            "persona=%r filter=%r",
            reason, getattr(persona, "id", None),
            getattr(persona, "slug", None) or getattr(persona, "name", None), dim_name,
        )
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": self.error_code,
                "message": (
                    "The query could not be run with the current access settings. "
                    "Contact a modeller for help."
                ),
            },
        )


def _coerce_filter(raw: Any) -> tuple[Optional[str], Any]:
    """Translate a default_filters value into (operator, value).

    Returns ``(None, None)`` when the value cannot be read as a filter: an
    value the shared validator rejects, including ambiguous operators or a
    BETWEEN range without exactly two bounds. ``merge_default_filters``
    refuses the query on that result; it never drops the filter.
    """
    if not persona_filter_value_is_valid(raw):
        return None, None
    if isinstance(raw, dict):
        return next(iter(raw.items()))
    if isinstance(raw, list):
        return "in", raw
    return "eq", raw


__all__ = [
    "PersonaDefaultFilterInvalid",
    "apply_persona_gate",
    "enforce_persona",
    "enforce_persona_gate",
    "load_persona",
    "merge_default_filters",
    "persona_includes_hidden",
    "resolve_execution_persona",
]
