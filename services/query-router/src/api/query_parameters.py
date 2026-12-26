"""Query parameters, named-list members, forced routes and grouping sets applied to a parsed query (Bug-10470: split out of ``routes``)."""
from __future__ import annotations

from src.api.query_contracts import DeployedSnapshotConflict, ExecuteRequest

import contextvars
from typing import Any
from typing import Optional

from fastapi import HTTPException
from fastapi import status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import Model
from shared.named_list_members import query_list_members
from shared.named_list_members import require_complete_list_result
from shared.named_object_names import reference_key
from shared.named_set_publication import NamedSetSnapshotInvalidError
from src.api.named_list_binding import bind_referenced_named_lists, calculated_list_sql
from src.ir.logical_query import DeployedSnapshotUnavailableError, LogicalQuery, raw_query_statement
from src.params.named_list_resolver import DYNAMIC_BUILDER_TYPES
from src.params.named_list_resolver import _max_members
from src.params.named_list_resolver import expand_named_lists
from src.params.named_list_resolver import named_lists_referenced
from src.params.named_list_resolver import stored_membership_admissible
from src.params.resolver import ParameterError
from src.params.resolver import placeholder_spans
from src.rewrite.source_sql import GROUPING_MARKER_PREFIX
from src.routing.named_query_resolver import sql_references_named_query_position
from src.security import Principal
from src.semantic.snapshot_resolver import SnapshotAuthority
from src.semantic.snapshot_resolver import resolve_serving_authority


async def _resolve_parameter_authority(
    model_id: str, db: AsyncSession,
) -> tuple[SnapshotAuthority, Any]:
    """Classify the parameter-serving authority for *model_id*, fail-closed.

    Returns ``(SnapshotAuthority.DEPLOYED, shape)`` or
    ``(SnapshotAuthority.UNDEPLOYED, None)``. It NEVER returns
    ``DEPLOYED_SNAPSHOT_INVALID`` to the caller: an invalid deployment is a
    typed 409. Failure to read the metadata database remains a 503.

    Bug-9397 (F-029-03): the old inline block wrapped the whole lookup in
    ``except Exception: pass``. An exception raised by ``db.get(Model, ...)``
    fired BEFORE the deploy pointer was known, so ``_deployed_params`` was still
    ``None`` — and ``None`` is the sentinel that means "undeployed, read the
    LIVE ORM". A transient database error on a DEPLOYED model therefore made the
    query resolve its parameters from DRAFT defaults and serve numbers under
    values that were never deployed. The fail-closed default it documented
    (``[]``) was only ever reached when the failure happened AFTER the pointer
    read, which is the harmless half of the window.

    "We could not read the model" is not "the model is undeployed". Refuse.
    """
    try:
        authority, shape = await resolve_serving_authority(model_id, db)
    except Exception as exc:
        _owner_api_query_failure_log.logger.warning(
            "Bug-9397: could not classify the deployed parameter authority for "
            "model %s (%s) — refusing the query rather than resolving "
            "parameters from live draft values (fail closed)",
            model_id, exc,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_DEPLOY_AUTHORITY_UNAVAILABLE_DETAIL,
        ) from exc
    if authority is SnapshotAuthority.DEPLOYED_SNAPSHOT_INVALID:
        raise DeployedSnapshotConflict()
    return authority, shape


_ALLOWED_FORCE_ROUTES = frozenset({"source", "aggregate", "pocket", "raw"})


def _validate_force_route(value: Optional[str]) -> None:
    """Reject unsupported ``force_route`` values at the HTTP boundary.

    Accepted values: ``source``, ``aggregate``, ``pocket``, ``raw``.

    Semantics (F-004-08): ``force_route`` pins one SPECIFIC route.
    ``"aggregate"`` runs the aggregate path only (the pocket matcher is
    skipped, so a matching pocket never wins); ``"pocket"`` runs the pocket
    path only (the aggregate matcher is skipped); ``"source"`` bypasses both.
    ``"raw"`` builds JOINs without aggregation and returns flat rows from
    the source — used for ungrouped queries (Power BI Import mode).
    Coverage validation, the percentile exactness gate, and structural
    bypasses (row-security, disabled model/aggregations, invalid objects, DAX
    time-variant) still run after forcing — so an incompatible force produces a
    ``NoAggregateMatchError`` (HTTP error) rather than silently returning a
    different route or an unrequested source result. Security is never weakened
    by a force; a force incompatible with active row-security errors out.
    """
    if value is None:
        return
    if value not in _ALLOWED_FORCE_ROUTES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"force_route must be one of {sorted(_ALLOWED_FORCE_ROUTES)!r}; "
                f"got {value!r}."
            ),
        )


def grouping_marker_name(dimension_name: str) -> str:
    """Marker column name projected for grain column *dimension_name*."""
    return f"{GROUPING_MARKER_PREFIX}{dimension_name}"


def _validate_grouping_sets(
    grouping_sets: Optional[list[list[str]]],
    force_route: Optional[str],
) -> None:
    """Reject a malformed grouping-sets request at the boundary.

    Shape only -- the subset-of-grain check needs the bound query and runs in
    :func:`_apply_grouping_sets`. A lattice needs no routing flag to be valid:
    :func:`_route_for_grouping_sets` computes it from the source. Only a
    request that pins another route is refused, because that route cannot
    serve a lattice.
    """
    if grouping_sets is None:
        return
    if force_route not in (None, "source"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "message": (
                    f"grouping_sets cannot be combined with force_route="
                    f"{force_route!r}. A rollup lattice is calculated from the "
                    "source: a stored aggregate or pocket cannot serve one "
                    "exactly for every aggregation (COUNT_DISTINCT and AVG do "
                    "not roll up). Remove force_route."
                ),
                "error_type": "grouping_sets_requires_source",
            },
        )
    if not grouping_sets:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "message": "grouping_sets must name at least one grouping set.",
                "error_type": "grouping_sets_invalid",
            },
        )
    for gs in grouping_sets:
        if not isinstance(gs, list) or any(not isinstance(n, str) for n in gs):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "message": (
                        "Each grouping set must be a list of semantic "
                        "dimension names."
                    ),
                    "error_type": "grouping_sets_invalid",
                },
            )


def _route_for_grouping_sets(body: "ExecuteRequest") -> "ExecuteRequest":
    """Decline accelerators for a rollup lattice (Bug-10957, inventory row A5).

    Whether a lattice request is valid does not depend on a routing flag the
    caller remembered to set. The query router computes every lattice from the
    source, so a request without ``force_route`` runs exactly as one that names
    ``"source"``; the gateway's explicit flag stays accepted and changes
    nothing.
    """
    if body.grouping_sets is None or body.force_route is not None:
        return body
    return body.model_copy(update={"force_route": "source"})


def _apply_grouping_sets(body: "ExecuteRequest", bound: Any) -> None:
    """Attach a validated grouping-sets lattice to the bound logical query.

    Every name must be a dimension in the BOUND query's GROUP BY grain. A name
    outside it is refused with a typed 422 rather than dropped: a silently
    ignored grouping set is a whole missing subtotal family in the client's
    pivot, and a name the binder never resolved has no physical column to render
    and was never checked against the persona's allow list.
    """
    if body.grouping_sets is None:
        return
    lq = bound.logical_query
    grain_by_lower = {g.lower(): g for g in (lq.grain or [])}
    normalised: list[list[str]] = []
    for gs in body.grouping_sets:
        resolved: list[str] = []
        for name in gs:
            canonical = grain_by_lower.get(name.lower())
            if canonical is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail={
                        "message": (
                            f"grouping_sets names {name!r}, which is not in "
                            "this query's GROUP BY grain. Every grouping set "
                            "must be a subset of the grain."
                        ),
                        "error_type": "grouping_sets_not_in_grain",
                    },
                )
            if canonical not in resolved:
                resolved.append(canonical)
        # A hierarchy caption is the already-bound companion of its key.
        # Keep it at that key's grain; All still groups neither of them.
        captions = getattr(bound, "execute_caption_columns", None) or {}
        for key in tuple(resolved):
            companion = captions.get(key)
            if companion in (lq.grain or []) and companion not in resolved:
                resolved.append(companion)
        normalised.append(resolved)
    lq.grouping_sets = normalised


# Bug-9893: depth guard for the live re-evaluation of a named list. The
# re-evaluation re-enters ``_handle_execute``, which resolves named lists again;
# a list whose own definition referenced a named list would otherwise recurse.
# One level is all the feature needs, so the inner pass refuses instead.
_named_list_live_depth: contextvars.ContextVar[int] = contextvars.ContextVar(
    "named_list_live_depth", default=0,
)


async def _named_list_member_overrides(
    body: _owner_api_query_contracts.ExecuteRequest,
    db: AsyncSession,
    *,
    named_lists: dict,
    persona: Any | None,
    persona_id: Optional[str],
    principal: Principal | None,
    user_identity: str,
    tenant_id: str,
    allow_live_evaluation: bool = True,
) -> dict[str, list] | None:
    """Live memberships for the named lists this caller may not be served stored.

    A dynamic membership has no durable proof of the current persona filters,
    CLS/RLS policy, or model generation. Recompute its definition through the
    existing ``_handle_execute`` path under this caller's persona and principal,
    then hand the governed members to ``expand_named_lists``. Authored static
    membership keeps its separate literal semantics.

    Returns ``None`` when nothing needs overriding.
    """
    import src.api.query_execution as query_execution

    referenced = named_lists_referenced(body.raw_query, named_lists, _input_dialect(body))
    dynamic = [
        nl for nl in referenced
        if nl.list_type == "sql_fixed" and nl.builder_type in DYNAMIC_BUILDER_TYPES
    ]
    if not dynamic:
        return None

    overrides: dict[str, list] = {}
    for nlist in dynamic:
        admissible, reason = stored_membership_admissible(
            nlist,
            persona_id=persona_id,
            principal_identity=getattr(principal, "user_identity", None),
            row_security_active=True,
        )
        if admissible and body.fact_group_id is None and not body.model_fact_groups and not body.model_personas:
            continue
        if not allow_live_evaluation:
            # /explain is a plan surface: it must not execute, and it must not
            # print a stored membership this caller may not be served (the
            # rewritten query it returns carries the member literals).
            raise ParameterError(
                f"Named list '{nlist.name}' cannot be planned for you: its "
                f"stored members have no current governed-scope proof, so "
                f"they are evaluated for you only when the query "
                f"actually runs."
            )
        _list_model = await db.get(Model, body.model_id)
        probe_sql = await calculated_list_sql(nlist, _list_model, db)
        if not probe_sql:
            raise ParameterError(
                f"Named list '{nlist.name}' cannot be served to you: its stored "
                f"members have no current governed-scope proof "
                f"and the model does not record its saved query. Ask a "
                f"modeller to open the model builder, save this list again, "
                f"and redeploy the model."
            )
        if _named_list_live_depth.get() > 0:
            raise ParameterError(
                f"Named list '{nlist.name}' cannot be evaluated here: a named "
                f"list definition may not itself depend on another named list "
                f"that has to be evaluated for your governed scope."
            )
        _owner_api_query_failure_log.logger.info(
            "Named list %s re-evaluated live for persona %s (stored membership "
            "inadmissible: %s) — Bug-9893.",
            nlist.name, persona_id, reason,
        )
        inner = _owner_api_query_contracts.ExecuteRequest(
            model_id=body.model_id,
            raw_query=probe_sql,
            protocol="jdbc",
            persona_id=persona_id,
            # A sql_query list may itself reference declared model parameters,
            # so the caller's session variables must reach the inner resolve.
            session_vars=body.session_vars,
            fact_group_id=body.fact_group_id,
            model_fact_groups=body.model_fact_groups,
            model_personas=body.model_personas,
        )
        token = _named_list_live_depth.set(_named_list_live_depth.get() + 1)
        try:
            # Rule-4 re-entry call site: the list is recomputed by the SAME
            # execute path this request is on, with this request's persona and
            # principal, so the persona surface is applied by the one authority.
            result = await query_execution._handle_execute(
                inner, db,
                user_identity=user_identity,
                principal=principal,
                persona_id=persona_id,
                persona=persona,
                tenant_id=tenant_id,
            )
        except HTTPException:
            raise
        except Exception as exc:
            _owner_api_query_failure_log.logger.error(
                "Live evaluation of named list %s failed for persona %s: %s",
                nlist.name, persona_id, exc,
            )
            raise ParameterError(
                f"Named list '{nlist.name}' could not be evaluated for your "
                f"governed scope. The query was not run."
            )
        finally:
            _named_list_live_depth.reset(token)

        # Every current list query returns exactly its member column. Measure
        # dependencies are internal to governed grouped-value planning.
        result_rows = getattr(result, "rows", None) or []
        try:
            require_complete_list_result(
                result_rows, query=inner.raw_query, builder_type=nlist.builder_type,
                member_cap=_max_members(), truncated=bool(getattr(result, "truncated", False)),
            )
        except ValueError as exc:
            raise ParameterError(f"Named list '{nlist.name}' {exc}") from exc
        returned = list(getattr(result, "columns", None) or []) or (
            list(result_rows[0]) if result_rows and isinstance(result_rows[0], dict) else []
        )
        if len(returned) > 1:
            raise ParameterError(
                f"Named list '{nlist.name}' must return exactly one column; "
                f"its query returns {len(returned)}. The query was not run."
            )
        try:
            members = query_list_members(result_rows, data_type=nlist.data_type)
        except ValueError as exc:
            raise ParameterError(f"Named list '{nlist.name}' returned a {exc}.") from exc
        overrides[reference_key(nlist.name)] = members

    return overrides or None


async def _bind_query_parameters(
    body: _owner_api_query_contracts.ExecuteRequest,
    db: AsyncSession,
    persona_id: Optional[str],
    *,
    persona: Any | None = None,
    principal: Principal | None = None,
    bearer: str = "",
    user_identity: str = "",
    tenant_id: str = "",
    allow_live_named_list_evaluation: bool = True,
) -> None:
    """Resolve and bind model parameters and named lists into
    ``body.raw_query`` in place.

    F-029-01: runs before parse, on the statement as the producer wrote it.
    The ``@param`` tokens sqlglot's parser would otherwise reject are
    replaced with type-safe typed literals of the request's input dialect,
    the dialect ``_parse`` reads the statement in. Resolution order is
    persona default filter > JDBC session variable > model default value.

    Named list expansion runs after parameter substitution, on remaining
    ``@name`` placeholders that match deployed named lists with
    ``list_type == "sql_fixed"``. Members render as sqlglot typed literals
    inside the author's ``IN (@Name)`` clause.

    Only SQL protocols (jdbc / mcp) carry ``@param`` tokens and
    ``SET app.*`` session variables.
    Short-circuits inside ``apply_parameters`` when the model declares no
    parameters, so non-parameterised queries pay only one indexed lookup.
    """
    # No ``@`` token -> nothing to bind. Skip persona load and the
    # parameter probe entirely (matches apply_parameters' fast path).
    if "@" not in body.raw_query:
        return
    # The statement is read in the dialect the producer wrote it in, so every
    # placeholder scan and every bound literal uses that same dialect: a value
    # rendered as a PostgreSQL literal means something else to a BigQuery,
    # Spark or MySQL reader (a backslash is an escape there).
    dialect = _input_dialect(body)

    # --- ONE authority for this request, classified FIRST (Bug-9397) ---------
    # Every ``@``-namespace lookup below — named lists, Named Query definitions,
    # the declared-parameter NAME SET, the parameter DEFINITIONS — is a read of
    # governed model content, so the authority that governs them all is settled
    # BEFORE any of them runs. Classifying first is what makes the refusal
    # coherent: an invalid deployment gets one typed 409 here,
    # instead of whichever lookup happened to touch the database first raising
    # an untyped 500. A Named Query reference to an invalid deployment gets the
    # 409 ``DEPLOYED_SNAPSHOT_INVALID`` both contracts name.
    #
    # The name set and the definitions in particular used to disagree: the
    # definitions were read from the deployed snapshot while the name set ran a
    # LIVE ``select(ModelParameter)``. A draft parameter that collided with a
    # DEPLOYED named list therefore 400'd production queries that should have
    # expanded the deployed list — an UNDEPLOYED edit breaking DEPLOYED serving,
    # which is exactly what deploy pinning exists to prevent, inverted. Both now
    # come from one request-pinned ``DeployedShape``, so the disagreement is
    # unrepresentable rather than merely fixed at two call sites.
    _nq_from_ref = sql_references_named_query_position(body.raw_query, dialect)
    query_spans = placeholder_spans(body.raw_query, dialect)
    _param_authority, _param_shape = await _resolve_parameter_authority(body.model_id, db)
    if _param_authority is SnapshotAuthority.DEPLOYED:
        declared_param_names = set(_param_shape.model_parameter_names)
        _deployed_params: list[dict[str, Any]] | None = list(
            _param_shape.model_parameters
        )
    else:
        # UNDEPLOYED: the live tables ARE the authority (authoring / editor
        # preview), mirroring the binder's undeployed fallback. ``None`` tells
        # ``apply_parameters`` to read the live ORM.
        _deployed_params = None
        from shared.db.models import ModelParameter as _MP
        _pr = await db.execute(
            select(_MP).where(_MP.model_id == body.model_id)
        )
        declared_param_names = {p.name for p in _pr.scalars().all()}

    # Only admitted definitions enter the placeholder namespace. Unavailable
    # lists receive the same handling as absent names, including in Explain.
    if persona is None and persona_id:
        persona = await _owner_security_persona_gate.load_persona(
            db, model_id=body.model_id, persona_id=persona_id,
        )
    named_lists = {}
    if _param_shape is not None:
        try:
            deployed_lists = await _owner_params_named_list_resolver.load_named_lists(body.model_id, db)
        except (DeployedSnapshotUnavailableError, NamedSetSnapshotInvalidError) as exc:
            raise DeployedSnapshotConflict(exc) from exc
        if deployed_lists:
            placeholders = {
                name.lower() for _, _, name in query_spans
                if name != "@"
            }
            named_lists = await bind_referenced_named_lists(
                placeholders, deployed_lists=deployed_lists, model=await db.get(Model, body.model_id),
                shape=_param_shape, db=db, persona=persona,
                principal=principal, query_scope=body,
                bearer=bearer,
            )

    named_list_declared: set[str] = set()
    for key, nlist in named_lists.items():
        named_list_declared.add(key)
        canon = f"@{nlist.name}" if not nlist.name.startswith("@") else nlist.name
        named_list_declared.add(canon)

    # Named Query references: an ``@name`` in FROM position is consumed by
    # the step-1.6 interceptor, NOT by parameter substitution or named list
    # expansion. Load the deployed definitions (cached, snapshot-backed) and
    # whitelist the referenced name so substitute_parameters does not reject
    # it as an unknown parameter, and the post-expansion leftover check does
    # not reject it before the interceptor can produce its specific error.
    _nq_definitions: dict = {}
    _nq_declared: set[str] = set()
    if _nq_from_ref is not None:
        try:
            _nq_definitions = await _owner_routing_named_query_resolver.load_named_queries(body.model_id, db)
        except DeployedSnapshotUnavailableError as _nq_err:
            raise DeployedSnapshotConflict(_nq_err) from _nq_err
        _nq_lower = _nq_from_ref.removeprefix("@").lower()
        # Whitelist the FROM-position name UNCONDITIONALLY: a model
        # parameter or named list never resolves in FROM position, and the
        # step-1.6 interceptor owns the specific error surface for every
        # outcome (served, unknown reference, wrong type, unsupported shape).
        _nq_declared = {_nq_lower, f"@{_nq_lower}"}

    # Law 6 (namespace collision): detect names that match BOTH a declared
    # parameter AND a named list, scoped to the placeholders actually present
    # in THIS query. A model-wide check would break all parameterized queries
    # when a single misconfigured list name collides with a parameter.
    if named_list_declared and declared_param_names:
        param_lower = {n.lower() for n in declared_param_names}

        # Only check placeholders actually used in this query.
        query_placeholder_lower = {name.lower() for _, _, name in query_spans}

        for lower_name in query_placeholder_lower:
            if lower_name in param_lower and lower_name in named_lists:
                # Look up the authored name for a clear error message.
                authored = named_lists[lower_name].name
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"'@{authored}' matches both a model parameter and a named list. "
                        f"Rename one to avoid ambiguity."
                    ),
                )

    # Law 6 (namespace collision, named queries): a FROM-position @name that
    # matches BOTH a declared parameter and a deployed Named Query is
    # ambiguous — fail loud at query time (legacy cross-table data; create-
    # time checks prevent new collisions).
    #
    # Compare bare names to mirror model-service's create-time comparison.
    #
    # Scoped to a Named Query that actually EXISTS in the deployed snapshot:
    # ``_nq_declared`` is populated for ANY FROM-position ``@name`` (it is the
    # substitution whitelist), so testing it alone would raise a
    # "matches both ... and a Named Query" refusal for ``SELECT * FROM @Region``
    # on a model that has a ``@Region`` parameter and no Named Query at all —
    # an error message that is simply untrue.
    if _nq_from_ref is not None and _nq_definitions and declared_param_names:
        _nq_bare = _nq_from_ref.lstrip("@").lower()
        param_bare = {n.lstrip("@").lower() for n in declared_param_names}
        if _nq_bare in param_bare and f"@{_nq_bare}" in _nq_definitions:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"'{_nq_from_ref}' matches both a model parameter and a "
                    f"Named Query. Rename one to avoid ambiguity."
                ),
            )

    # Persona default filters take top precedence. Under the explicit targeting
    # contract (L13-PERSONA-AT / Q2 Option B), bare keys remain dimension
    # filters and ONLY authored ``@Name`` keys are parameter overrides. Do not
    # reconstruct an ``@`` key from a bare dimension: when a dimension and a
    # parameter intentionally share a name, that would silently change the
    # meaning of the persisted persona. The later persona gate consumes the
    # same loaded row and already skips explicit ``@`` keys.
    persona_filters: dict[str, Any] = {}
    if persona is not None:
        raw_filters = persona.default_filters or {}
        # Only explicit ``@`` keys are parameter overrides. Bare keys are left
        # for persona_gate.merge_default_filters to apply as dimensions.
        # Only scalar/list values are valid as parameter overrides.
        # Operator-shaped dicts (e.g. {"gte": 100}) are dimension-level
        # WHERE filters handled by merge_default_filters, not parameter
        # values -- forwarding them would cause a type-coercion failure
        # in the resolver.  Date-range {from,to} dicts ARE valid
        # parameter overrides (Bug-6413), so we allow those through.
        persona_filters = {}
        for k, v in raw_filters.items():
            if isinstance(v, dict) and not ("from" in v and "to" in v):
                # Operator dict (e.g. {"gte": 100}) -- skip, not a param.
                continue
            if k.startswith("@"):
                persona_filters[k] = v

    # ``_deployed_params`` / ``declared_param_names`` were resolved above from
    # the ONE request-pinned authority (F-029-01 / Bug-6422 / Bug-9397).
    try:
        _extra_declared: set[str] | None = None
        if named_list_declared or _nq_declared:
            _extra_declared = set(named_list_declared) | set(_nq_declared)
        body.raw_query = await _owner_params_resolver.apply_parameters(
            model_id=body.model_id,
            sql=body.raw_query,
            session_vars=body.session_vars,
            persona_filters=persona_filters,
            db=db,
            dialect=dialect,
            extra_declared_names=_extra_declared,
            deployed_params=_deployed_params,
            resolved_out=body.resolved_parameters,
        )
    except ParameterError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error_type": "query_parameter_invalid", "message": str(e)},
        ) from e

    # Named list expansion: remaining @name placeholders that match
    # deployed sql_fixed named lists are expanded to typed IN-list literals.
    # declared_param_names is already loaded above (Law 6 collision check).
    if "@" in body.raw_query and named_lists:
        # Bug-9893: a DYNAMIC list's stored membership was materialised under
        # whoever last pressed Refresh. Serve it to this caller only where that
        # caller's filters demonstrably apply; otherwise evaluate the list live
        # over this caller's own persona model query.
        try:
            _member_overrides = await _named_list_member_overrides(
                body, db,
                named_lists=named_lists,
                persona=persona,
                persona_id=persona_id,
                principal=principal,
                user_identity=user_identity,
                tenant_id=tenant_id,
                allow_live_evaluation=allow_live_named_list_evaluation,
            )
        except ParameterError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
        try:
            body.raw_query, audit_entries = expand_named_lists(
                body.raw_query,
                named_lists,
                dialect=dialect,
                declared_param_names=declared_param_names,
                member_overrides=_member_overrides,
            )
            if audit_entries:
                _owner_api_query_failure_log.logger.info(
                    "Named list expansion: %s (model=%s)",
                    ", ".join(audit_entries),
                    body.model_id,
                )
        except ParameterError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
            )

    # Post-expansion leftover check: if @-placeholders remain after both
    # parameter substitution and named list expansion, raise a clear error
    # rather than letting the parser produce a cryptic syntax error.
    # This covers the case where the model has no declared parameters
    # (apply_parameters returns early) but the query has @-placeholders
    # that match neither parameters nor named lists.
    # A FROM-position @name is EXEMPT: it is a Named Query reference (exact
    # or decorated) and the step-1.6 interceptor owns its specific error.
    if "@" in body.raw_query:
        leftover = placeholder_spans(body.raw_query, dialect)
        if leftover:
            _nq_exempt = (
                sql_references_named_query_position(body.raw_query, dialect)
            )
            names = sorted({
                name for _, _, name in leftover
                if not (
                    _nq_exempt
                    and name.lstrip("@").lower() == _nq_exempt.removeprefix("@").lower()
                )
            })
            if names:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Unknown placeholder(s) {names} in query. "
                        f"These do not match any declared model parameter or named list."
                    ),
            )


def _input_dialect(body: _owner_api_query_contracts.ExecuteRequest) -> str:
    """The sqlglot dialect the request's statement is parsed in (see ``_parse``)."""
    return _owner_parsing_sql_parser._normalize_dialect(getattr(body, "dialect", None))


def _parse(
    body: _owner_api_query_contracts.ExecuteRequest,
    *,
    admitted_query: LogicalQuery | None = None,
):
    from shared.catalog_naming import quote_hyphenated_catalog_fields
    sql = quote_hyphenated_catalog_fields(body.raw_query)
    dialect = _input_dialect(body) if admitted_query is not None else None
    if (
        admitted_query is not None
        and admitted_query.raw_query == sql
        and admitted_query.input_dialect == dialect
    ):
        # Rebuild only syntax-derived fields. The new body owns its protocol
        # and request options, and still goes through its own governed binding.
        logical_query = _owner_parsing_sql_parser.logical_query_from_statement(
            raw_query_statement(admitted_query), sql, body.model_id,
            protocol=body.protocol, dialect=dialect,
        )
    else:
        logical_query = _owner_parsing_sql_parser.parse_sql_to_ir(
            sql, body.model_id, protocol=body.protocol, input_dialect=body.dialect,
        )
    logical_query.relation_aliases = dict(body.relation_aliases)
    return logical_query

_DEPLOY_AUTHORITY_UNAVAILABLE_DETAIL = (
    "The deployed model snapshot could not be read, so this query's model "
    "parameters cannot be resolved against the deployed contract. The query "
    "was refused (fail closed); retry shortly."
)

import src.api.query_contracts as _owner_api_query_contracts
import src.api.query_failure_log as _owner_api_query_failure_log
import src.params.named_list_resolver as _owner_params_named_list_resolver
import src.params.resolver as _owner_params_resolver
import src.parsing.sql_parser as _owner_parsing_sql_parser
import src.routing.named_query_resolver as _owner_routing_named_query_resolver
import src.security.persona_gate as _owner_security_persona_gate
