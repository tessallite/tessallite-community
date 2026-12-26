"""Deployed catalogue of parameters, Named Lists and Named Queries."""
from __future__ import annotations

from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

import shared.auth.middleware as auth_middleware
import shared.auth.project_access as _owner_auth_project_access
import shared.db.session as _owner_db_session
import shared.middleware.internal_bypass as middleware_internal_bypass
import src.api.field_surface as _owner_api_field_surface
import src.api.named_query_execution as api_named_query_execution
import src.api.query_contracts as _owner_api_query_contracts
import src.api.query_explain as query_explain
import src.api.query_failure_log as _owner_api_query_failure_log
import src.api.query_parameters as _owner_api_query_parameters
import src.params.named_list_resolver as _owner_params_named_list_resolver
import src.routing.named_query_resolver as _owner_routing_named_query_resolver
import src.security as _owner_src_security
import src.security.persona_gate as security_persona_gate
from shared.auth.middleware import CurrentUser, require_capability_or_service_scope
from shared.auth.service_principal import SCOPE_POCKET_REFRESH
from shared.db.models import Model
from shared.middleware.internal_bypass import INTERNAL_BYPASS_HEADER
from shared.named_set_publication import NamedSetSnapshotInvalidError
from shared.named_query.population_contract import (
    NQ_CANONICAL_DIALECT,
    NQ_CANONICAL_FORCE_ROUTE,
    NQ_CANONICAL_INCLUDE_HIDDEN,
    NQ_CANONICAL_PROTOCOL,
)
from shared.named_query.star_expansion import expand_named_query_star_definition
from src.api.field_surface import _parse_model_personas
from src.api.named_query_execution import _deployed_named_query_snapshot
from src.api.query_contracts import (
    DeployedNamedObjectsResponse,
    DeployedNamedQueryInfo,
    DeployedNamedQueryOutputColumn,
    DeployedNamedSetInfo,
    DeployedParameterInfo,
    ExecuteRequest,
)
from src.api.query_route import QueryRoute
from src.ir.logical_query import DeployedSnapshotUnavailableError, SemanticBindingError
from src.params.resolver import colliding_sigil_bare_names, parameter_session_var_key
from src.security import Principal
from src.security.named_query_visibility import bind_named_object_projections
from src.semantic.snapshot_resolver import SnapshotAuthority

router = APIRouter(route_class=QueryRoute)


# ---------------------------------------------------------------------------
# Deployed @-object catalogue (Bug-9219 / Bug-9224 backend contract)
# ---------------------------------------------------------------------------
#
# A SQL client — the SPA Query Panel, the MCP server, an agent — can write three
# kinds of ``@name`` token, and until now had NO way to discover which ones this
# model actually offers:
#
#   * ``@Param``      a model parameter, substituted as a typed literal;
#   * ``IN (@List)``  a named list, expanded to typed literals;
#   * ``FROM @NQ``    a Named Query reference.
#
# The SPA's only source was model-service's LIVE draft CRUD endpoints, which
# describe the DRAFT model — so the picker would offer objects that queries
# cannot resolve (undeployed) and hide ones they can. That is the same authority
# split this lane closes everywhere else, so the catalogue is served from the
# DEPLOYED SNAPSHOT and fails closed exactly like the serving path.
#
# ``sql_usable`` is the field the picker gates on, and ``unusable_reason`` is a
# STABLE CODE (never prose) so the client can translate it. An MDX-expression
# named set is genuinely not SQL-expandable — it has no member list, only a
# ``TopCount(...)`` / ``Filter(...)`` expression that needs an MDX evaluator —
# so the honest contract is to SAY SO in a machine-readable way rather than let
# every client rediscover it from a 400 body.

# Named-set reasons.
NAMED_OBJECT_MDX_ONLY = "mdx_only"
NAMED_OBJECT_NO_MEMBERS = "no_members"
# Parameter reason (R2-PCR-002 / Bug-9541): a deployed sigil+bare collision
# cannot be addressed by supported ``@Name`` placeholders, so both catalogue
# rows must fail closed rather than advertise a dead ``app.legacy.*`` override.
PARAMETER_SIGIL_BARE_COLLISION = "sigil_bare_name_collision"


@router.get(
    "/models/{model_id}/named-objects",
    response_model=DeployedNamedObjectsResponse,
)
async def list_deployed_named_objects(
    model_id: str,
    request: Request,
    persona_id: Optional[str] = Query(default=None),
    fact_group_id: str | None = None,
    model_fact_group: Annotated[list[str] | None, Query()] = None,
    model_persona: Annotated[list[str] | None, Query()] = None,
    expected_deployed_version_id: str | None = None,
    include_named_sets: bool = True,
    current_user: CurrentUser = Depends(
        require_capability_or_service_scope("query", SCOPE_POCKET_REFRESH)
    ),
) -> DeployedNamedObjectsResponse:
    """The deployed ``@``-object catalogue for a SQL client.

    Answers the question every SQL surface has to answer before it can offer an
    ``@`` picker or explain a rejection: *which parameters, named sets and Named
    Queries can a query on THIS model actually resolve right now?*

    Definitions come from the deployed snapshot. A Named Query must also
    retain its live identity, so a deletion takes effect in the catalogue and
    on the serving path before the next deployment. An undeployed model
    returns empty lists (nothing is resolvable, which is the truth); a deployed
    model with an invalid snapshot returns a typed 409 rather than an empty
    catalogue that reads like "this model has no parameters".

    Bug-9186 / audit row A17: the Named Query half of the catalogue is scoped
    to the CALLER'S EFFECTIVE PERSONA — advertised iff the definition binds
    over that persona's model query (rule 4). It used to apply no persona
    filter at all, so this route (which an embed token reaches) offered every
    deployed Named Query to every persona, including the ones the executor
    then refused. ``persona_id`` lets a privileged caller ask for the view a
    particular persona variant gets; ``resolve_execution_persona`` refuses the
    request when the caller may not adopt that persona.

    ``include_named_sets=false`` is for a caller that reads only the Named
    Queries: every named set is otherwise bound for the persona first, and
    ``named_sets`` is then empty in the answer.
    """
    auth_middleware.enforce_model_scope(current_user, model_id)
    internal_header = request.headers.get(INTERNAL_BYPASS_HEADER, "")
    async for db in _owner_db_session.get_tenant_db(current_user.tenant_id):
        await _owner_auth_project_access.load_authorized_model(
            db, current_user, model_id=model_id, min_role="viewer",
            service_scope_verified=True,
        )
        effective_persona = await security_persona_gate.resolve_execution_persona(
            db, current_user=current_user, model_id=model_id,
            requested_persona_id=persona_id,
        )
        # Bug-10565: the bind probe plans under the CALLER'S principal, so a
        # row-security refusal that ``/execute`` would raise for this user
        # also withholds the object from this user's catalogue.
        return await _build_deployed_named_objects(
            model_id, db, persona=effective_persona,
            current_user=current_user,
            principal=_owner_src_security.Principal.from_current_user(current_user),
            query_scope=_owner_api_query_contracts.ExecuteRequest(model_id=model_id, raw_query="", fact_group_id=fact_group_id,
                model_fact_groups=_parse_model_personas(model_fact_group or [], label="model_fact_group"),
                model_personas=_parse_model_personas(model_persona or [])),
            expected_deployed_version_id=expected_deployed_version_id,
            include_named_sets=include_named_sets,
            include_withdrawn=internal_header.isascii() and middleware_internal_bypass.is_internal_request_header(internal_header),
        )


def _named_query_output_columns(raw: Any) -> list[DeployedNamedQueryOutputColumn]:
    """Normalise a snapshot's ``output_columns`` to the published shape.

    The producer stores ``{"name", "type"}`` dicts, but a legacy snapshot may
    hold bare strings. Both are accepted; anything unnamed is dropped rather
    than published as an empty column.
    """
    out: list[DeployedNamedQueryOutputColumn] = []
    for col in raw or ():
        if isinstance(col, dict):
            name = col.get("name")
            if name:
                out.append(
                    DeployedNamedQueryOutputColumn(
                        name=str(name),
                        type=(str(col["type"]) if col.get("type") else None),
                    )
                )
        elif col:
            out.append(DeployedNamedQueryOutputColumn(name=str(col)))
    return out


def _is_query_bind_refusal(exc: HTTPException) -> bool:
    return (
        exc.status_code in (status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN)
        or _owner_api_field_surface._is_plain_bind_refusal(exc)
    )


async def _bind_named_object_for_persona(
    model_id: str, db: AsyncSession, persona: Any, definition_sql: str,
    principal: Principal | None = None,
    query_scope: _owner_api_query_contracts.ExecuteRequest | None = None,
    *,
    deployed_snapshot: dict[str, Any] | None = None,
    require_verdicts: bool = False,
    bearer: str = "",
) -> tuple[str, ...] | None:
    """Plan the definition over the caller's governed model without executing it.

    The rule-4 "equivalent by construction" re-entry: the deployed definition
    is planned through ``_handle_explain`` under the persona, which parses,
    binds over the persona surface, merges the persona's default
    filters and routes through ``route_query`` (column-level security,
    row-security compilation) without executing anything. Catalogue discovery
    requires a verdict for each definition. A parse, bind or access refusal
    withholds the object, while an unavailable authority fails discovery.
    """
    try:
        try:
            expanded_definition = expand_named_query_star_definition(definition_sql, deployed_snapshot)
        except ValueError:
            # The deployed star definition has no exposed fields to project.
            return None
        star_expanded = expanded_definition != definition_sql
        probe = ExecuteRequest(
            model_id=model_id,
            raw_query=expanded_definition,
            protocol=NQ_CANONICAL_PROTOCOL,
            dialect=NQ_CANONICAL_DIALECT,
            include_hidden=NQ_CANONICAL_INCLUDE_HIDDEN,
            force_route=NQ_CANONICAL_FORCE_ROUTE,
            persona_id=str(persona.id) if persona is not None else None,
            fact_group_id=query_scope.fact_group_id if query_scope else None,
            model_fact_groups=query_scope.model_fact_groups if query_scope else None,
            model_personas=query_scope.model_personas if query_scope else None,
            session_vars=query_scope.session_vars if query_scope else {},
        )
        # Bug-10565: plan under the caller's principal so the probe sees the
        # same row-security compilation (and refusals) ``/execute`` applies.
        plan = await query_explain._handle_explain(
            probe, db, principal=principal,
            persona_id=probe.persona_id, persona=persona,
            star_expanded_projection=star_expanded,
            named_object_bearer=bearer,
        )
        if star_expanded:
            return plan._named_query_star_projection or None
        return ()
    except HTTPException as exc:
        if isinstance(exc, _owner_api_query_contracts.DeployedSnapshotConflict):
            raise
        if require_verdicts and exc.status_code == status.HTTP_409_CONFLICT:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Deployed model changed; reload named objects",
            ) from exc
        if require_verdicts and not (
            exc.status_code == status.HTTP_404_NOT_FOUND or _is_query_bind_refusal(exc)
        ):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=_DEPLOY_AUTHORITY_CATALOGUE_UNAVAILABLE_DETAIL,
            ) from exc
        _owner_api_query_failure_log.logger.debug(
            "Bug-9186: Named Query definition does not bind for persona %s on "
            "model %s (HTTP %s); withholding it from the catalogue.",
            getattr(persona, "id", None), model_id, exc.status_code,
        )
    except Exception as exc:  # noqa: BLE001 - fail closed on any fault
        _owner_api_query_failure_log.logger.warning(
            "Named object bind probe failed for persona %s on model %s: %s",
            getattr(persona, "id", None), model_id, exc, exc_info=True,
        )
        if require_verdicts:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=_DEPLOY_AUTHORITY_CATALOGUE_UNAVAILABLE_DETAIL,
            ) from exc
    return None


async def _build_deployed_named_objects(
    model_id: str, db: AsyncSession, *, persona: Any | None = None,
    current_user: CurrentUser | None = None,
    principal: Principal | None = None,
    query_scope: ExecuteRequest | None = None,
    expected_deployed_version_id: str | None = None,
    include_withdrawn: bool = False,
    include_named_sets: bool = True,
) -> DeployedNamedObjectsResponse:
    """Assemble the deployed ``@``-object catalogue. See the route above."""
    try:
        authority, shape = await _owner_api_query_parameters._resolve_parameter_authority(model_id, db)
    except HTTPException as exc:
        # L2-F11: the shared refusal names "this query's model parameters".
        # This route carries no query, so re-flavour the 503 for the catalogue
        # caller rather than describing something that does not exist. Every
        # other status passes through untouched.
        if exc.status_code != status.HTTP_503_SERVICE_UNAVAILABLE:
            raise
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_DEPLOY_AUTHORITY_CATALOGUE_UNAVAILABLE_DETAIL,
        ) from exc
    if authority is not SnapshotAuthority.DEPLOYED or shape is None:
        if query_scope and (query_scope.fact_group_id or query_scope.model_fact_groups):
            raise HTTPException(status_code=409, detail="Model is not deployed")
        return DeployedNamedObjectsResponse(model_id=str(model_id))

    from src.semantic.snapshot_resolver import validate_requested_fact_group
    group = query_scope.requested_group_for(model_id) if query_scope else None
    try:
        if group is not None:
            validate_requested_fact_group(shape, group, model_label=model_id)
    except SemanticBindingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if expected_deployed_version_id is not None and str(getattr(await db.get(Model, model_id), "deployed_version_id", "")) != expected_deployed_version_id:
        raise HTTPException(status_code=409, detail="Deployed model changed; reload named objects")
    scoped = bool(query_scope and (query_scope.fact_group_id or query_scope.model_fact_groups or query_scope.model_personas))

    canonical_names = [
        str(p.get("name") or "")
        for p in shape.model_parameters
        if p.get("name")
    ]
    colliding_bare = colliding_sigil_bare_names(canonical_names)
    parameters = [
        DeployedParameterInfo(
            name=canonical.lstrip("@"),
            canonical_name=canonical,
            param_type=str(p.get("param_type") or "string"),
            display_name=p.get("display_name"),
            description=p.get("description"),
            default_value=p.get("default_value"),
            allowed_values=p.get("allowed_values"),
            has_default=p.get("default_value") is not None,
            session_var_key=parameter_session_var_key(
                canonical, colliding_bare=colliding_bare,
            ),
            # R2-PCR-002: both the ``@Bare`` and bare rows fail closed when they
            # collide — supported SQL can only address ``@Name``, so advertising
            # a usable ``app.legacy.*`` override would be a silent no-op.
            sql_usable=(canonical.lstrip("@").lower() not in colliding_bare),
            unusable_reason=(
                PARAMETER_SIGIL_BARE_COLLISION
                if canonical.lstrip("@").lower() in colliding_bare
                else None
            ),
        )
        for p in shape.model_parameters
        for canonical in (str(p.get("name") or ""),)
        if p.get("name")
    ]

    # Named sets and Named Queries come from the SAME deployed snapshot the
    # serving path reads (both loaders are snapshot-backed and cached), so the
    # catalogue cannot advertise an object a query would then fail to resolve.
    named_sets: list[DeployedNamedSetInfo] = []
    try:
        _lists = (
            await _owner_params_named_list_resolver.load_named_lists(model_id, db)
            if include_named_sets else {}
        )
    except (NamedSetSnapshotInvalidError, DeployedSnapshotUnavailableError) as exc:
        raise _owner_api_query_contracts.DeployedSnapshotConflict(exc) from exc
    except HTTPException:
        raise
    except Exception as exc:
        _owner_api_query_failure_log.logger.warning(
            "The deployed named-set catalogue for model %s could not be read (%s)",
            model_id, exc,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_DEPLOY_AUTHORITY_CATALOGUE_UNAVAILABLE_DETAIL,
        ) from exc
    bearer = getattr(current_user, "raw_token", "") or ""
    if _lists:
        from src.api.named_list_binding import bind_mdx_sets, bind_sql_lists

        model = await db.get(Model, model_id)
        sql_lists = [entry for entry in _lists.values() if entry.list_type == "sql_fixed"]
        visible_sets = await bind_sql_lists(
            sql_lists, model=model, shape=shape, db=db, persona=persona,
            principal=principal, query_scope=query_scope,
            require_verdicts=True, bearer=bearer,
        )
        if any(entry.list_type != "sql_fixed" for entry in _lists.values()):
            visible_sets |= await bind_mdx_sets(
                model=model, db=db, persona=persona, query_scope=query_scope,
                bearer=bearer, require_verdicts=True,
            )
        for nlist in _lists.values():
            name = nlist.name
            if name not in visible_sets:
                continue
            calculated = nlist.builder_type in _owner_params_named_list_resolver.DYNAMIC_BUILDER_TYPES
            member_count = None if calculated else len(nlist.members or ())
            if nlist.list_type != "sql_fixed":
                reason = NAMED_OBJECT_MDX_ONLY
            elif member_count == 0:
                reason = NAMED_OBJECT_NO_MEMBERS
            else:
                reason = None
            named_sets.append(
                DeployedNamedSetInfo(
                    name=nlist.name,
                    list_type=str(nlist.list_type or ""),
                    sql_usable=reason is None,
                    member_count=member_count,
                    data_type=nlist.data_type,
                    unusable_reason=reason,
                )
            )

    named_queries: list[DeployedNamedQueryInfo] = []
    withdrawn_names: dict[str, str] = {}
    try:
        live, withdrawn = await _owner_routing_named_query_resolver.load_named_query_availability(
            model_id, db,
        )
        _nq_defs = live | withdrawn if include_withdrawn else live
    except DeployedSnapshotUnavailableError as exc:
        raise _owner_api_query_contracts.DeployedSnapshotConflict(exc) from exc
    except HTTPException:
        raise
    except Exception as exc:
        _owner_api_query_failure_log.logger.warning(
            "The deployed Named Query catalogue for model %s could not be read (%s)",
            model_id, exc,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_DEPLOY_AUTHORITY_CATALOGUE_UNAVAILABLE_DETAIL,
        ) from exc
    _model = await db.get(Model, model_id)
    try:
        _snapshot = (
            await _deployed_named_query_snapshot(db, _model) if _nq_defs else None
        )
    except DeployedSnapshotUnavailableError as exc:
        raise _owner_api_query_contracts.DeployedSnapshotConflict(exc) from exc
    projections = await bind_named_object_projections(
        list(_nq_defs.values()),
        probe=lambda sql: _bind_named_object_for_persona(
            str(model_id), db, persona, sql, principal, query_scope,
            deployed_snapshot=_snapshot, require_verdicts=True, bearer=bearer,
        ),
    )
    for key, nq in _nq_defs.items():
        projection = projections.get(nq.name.strip().lower())
        if projection is None:
            continue
        if key in withdrawn:
            withdrawn_names[nq.name] = nq.id
            continue
        output_columns = _named_query_output_columns(nq.output_columns)
        if projection:
            # The bind supplies the published names and their order. The
            # deployed metadata supplies descriptive types for those names.
            output_types = {column.name: column.type for column in output_columns}
            output_columns = [
                DeployedNamedQueryOutputColumn(name=name, type=output_types.get(name))
                for name in projection
            ]
        artifact_types, artifact_generation = (
            await api_named_query_execution._current_named_query_artifact_types(db, _model, nq, _snapshot)
            if _snapshot is not None and not scoped else ({}, None)
        )
        named_queries.append(
            DeployedNamedQueryInfo(
                id=nq.id,
                name=nq.name,
                shape=nq.shape,
                sql_usable=True,
                description=nq.description,
                display_folder=nq.display_folder,
                output_columns=output_columns,
                artifact_column_types={
                    column.name: artifact_types[column.name]
                    for column in output_columns if column.name in artifact_types
                },
                artifact_generation=artifact_generation,
            )
        )

    # The deploy pointer the catalogue was built from. A client caches on it and
    # refetches when it moves, which is the same key every deploy-scoped cache
    # in this service uses. ``db.get`` is the session-identity-map read that
    # ``resolve_serving_authority`` already performed above, so it costs nothing.
    _dvid = getattr(_model, "deployed_version_id", None) if _model else None

    return DeployedNamedObjectsResponse(
        model_id=str(model_id),
        deployed_version_id=str(_dvid) if _dvid is not None else None,
        parameters=sorted(parameters, key=lambda p: p.name.lower()),
        named_sets=sorted(named_sets, key=lambda n: n.name.lower()),
        named_queries=sorted(named_queries, key=lambda n: n.name.lower()),
        withdrawn_named_queries=withdrawn_names if include_withdrawn else None,
    )


# Transient catalogue read failures can be retried.
_DEPLOY_AUTHORITY_CATALOGUE_UNAVAILABLE_DETAIL = (
    "The deployed model snapshot could not be read, so the model's deployed "
    "named objects cannot be listed. The request was refused (fail closed); "
    "retry shortly."
)
