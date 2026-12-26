"""Drill-through REST endpoints — semantic gateway path.

``POST /v1/measures/{measure_id}/drill-through``
``POST /v1/measures/{measure_id}/drill-options``

All drill queries route through the query-router's parse → bind →
route → rewrite → execute pipeline via ``_handle_execute``.  This
ensures UDA expansion, row security, persona gating, and aggregate
routing apply automatically.

Hierarchy-aware: ``/drill-options`` returns drillable hierarchies for a
cell; ``/drill-through`` accepts ``hierarchy_id`` and steps down one
level at a time.
"""
from __future__ import annotations

import logging
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Literal, Optional
from uuid import UUID

from src.api.query_route import QueryRoute
from src.api.rate_limit import check_rate_limit

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlglot import exp

from shared.audit.impersonation import record_impersonation
from shared.auth.middleware import CurrentUser, enforce_model_scope, require_capability
from shared.auth.project_access import load_authorized_model
from shared.db.models import Measure, Model, ModelVersion
from shared.db.session import get_tenant_db
from shared.security import Principal
from src.api._sql_disclosure import consumer_route_reason, may_disclose_physical_sql
from src.api._simulate import (
    persona_current_user_for_principal,
    SimulatedPersonaUser,
    resolve_principal,
    simulate_headers_present,
)
from src.api.field_surface import persona_field_surface
from src.api.field_surface_groups import probe_sql
from src.api.filter_contract import StrictModel
from src.api.measure_values import encode_dimension_values
from src.api.query_contracts import DeployedSnapshotConflict, ExecuteRequest, ResultFreshness, WireResultRows
from src.api.query_execution import _handle_execute, check_expected_deployment
from src.api.query_explain import _handle_explain
from src.api.query_parameters import _validate_force_route
from src.drill.cursor import UNSUPPORTED_CURSOR_VALUE, CursorValidationError
from src.drill.predicate import DrillPredicateError, compile_predicate
from src.drill.semantic_builder import (
    DrillDimension,
    DrillProjection,
    DrillSemanticError,
    DrillableHierarchy,
    HierarchyPathEntry,
    build_drill_sql,
    filter_drillable_by_persona,
    resolve_drill_options,
)
from src.execution.dispatcher import member_lookahead
from src.ir.logical_query import DeployedSnapshotUnavailableError, ModelNotDeployedError
from src.security.persona_gate import persona_denied, resolve_execution_persona
from src.semantic.snapshot_resolver import require_deployed_shape

logger = logging.getLogger(__name__)

router = APIRouter(route_class=QueryRoute, tags=["drill-through"])


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

DRILL_SUPPORTED_OPS = (
    "eq", "neq", "gt", "gte", "lt", "lte",
    "like", "ilike", "in", "between", "is_null", "is_not_null",
)


class DrillThroughFilter(StrictModel):
    column: str = Field(pattern=r"\S", description="Semantic column name, with at least one non-space character.")
    op: str = Field(
        default="eq",
        description="One of: " + " | ".join(DRILL_SUPPORTED_OPS),
    )
    value: Any | None = None

    def predicate_spec(self) -> dict[str, Any]:
        # Keep the normalized nullary shape used by existing drill cursors.
        missing = "value" not in self.model_fields_set and self.op.lower() not in ("is_null", "is_not_null")
        excluded = {"value"} if missing else None
        return self.model_dump(exclude=excluded)


class DrillThroughRequest(StrictModel):
    fact_group_id: Optional[str] = None
    expected_deployed_version_id: str | None = None
    expect_base_persona: bool = False
    model_fact_groups: Optional[dict[str, str]] = None
    model_personas: Optional[dict[str, str]] = None
    filters: list[DrillThroughFilter] = Field(default_factory=list)
    grouping_alternatives: list[list[DrillThroughFilter]] = Field(
        default_factory=list,
        description="Alternative cell tuples: OR between tuples, AND within each tuple.",
    )
    grouping_levels: list[DrillThroughFilter] = Field(
        default_factory=list,
        description="Cell-position constraints — e.g. country=US, quarter=2024-Q2.",
    )
    cursor: str | None = None
    limit: int | None = Field(
        default=None,
        description="Page size. Clamped server-side; default 1000, max 10000.",
    )
    persona_id: Optional[str] = Field(
        default=None,
        description="Persona-as-catalog scope. Persona gating is applied by the /execute pipeline.",
    )
    detail_rows: bool = Field(
        default=False,
        description=(
            "Return the contributing detail rows, whatever hierarchies are "
            "drillable from the cell; no hierarchy is stepped down. An OLAP "
            "client's DRILLTHROUGH asks for this unless its cell sits on "
            "exactly one hierarchy above its lowest level, in which case it "
            "names that hierarchy in hierarchy_id instead. The columns "
            "are the measure's drill-through column set, else the model's "
            "default set, else every attribute of the model that can be "
            "listed beside a row of the measure's table. Columns outside the "
            "caller's persona model are left out."
        ),
    )
    hierarchy_id: Optional[str] = Field(
        default=None,
        description="Which hierarchy to drill down. When omitted and exactly "
        "one hierarchy is drillable, it is chosen automatically.",
    )
    override_agg: Optional[str] = Field(
        default=None,
        description=(
            "Bug-6273: aggregate to apply to the measure on a hierarchy "
            "step-down, overriding the measure's default_agg. The pivot column "
            "the user drilled from may have been aggregated with a non-default "
            "function (e.g. a SUM measure shown as AVG); passing that column's "
            "chosen aggregate keeps the drilled hierarchy total consistent with "
            "the clicked cell. Validated against the supported aggregate set; "
            "an unsupported value is a 400. Omit this field or use AS_DEFINED to apply the "
            "measure's model definition at the drilled grain. Ignored in leaf detail mode."
        ),
    )
    force_route: Optional[str] = Field(
        default=None,
        description=(
            'Optional route override; "source" keeps force-live drill '
            "investigations on source data so they are not silently served "
            "from an aggregate/pocket."
        ),
    )
    # Wave C #11 / B1: XMLA <Parameters> forwarded by the gateway as
    # ``app.<name>`` → value. A DRILLTHROUGH is a result-bearing query of the
    # same Execute, so the detail query must resolve the same declared model
    # parameters (row-security / default filters) as the main /execute path.
    # Producer: gateway router_client.execute_drill_through. Consumer: this
    # handler threads it into the ExecuteRequest below so _handle_execute's
    # apply_parameters() scopes the drill SQL identically. Absent this field,
    # Pydantic would silently drop the gateway's session_vars and the drill
    # would run UNSCOPED. Field name MUST match ExecuteRequest.session_vars.
    session_vars: Optional[dict[str, str]] = None


class DrillThroughPageInfo(BaseModel):
    cursor: str
    next_cursor: str | None = None
    has_more: bool


class DrillDimensionOut(BaseModel):
    id: str
    name: str
    display_name: str


class HierarchyPathEntryOut(BaseModel):
    level_name: str
    dimension_name: str
    value: Any | None = None


class DrillableHierarchyOut(BaseModel):
    hierarchy_id: str
    hierarchy_name: str
    current_level_name: str
    next_level_name: str


class DrillThroughResponse(BaseModel):
    project_id: str | None
    model_id: str
    model_name: str | None
    persona_id: str | None
    persona_name: str | None
    complete: bool
    columns: list[str]
    rows: WireResultRows
    column_types: dict[str, str] = Field(default_factory=dict)
    measure_column: str | None = None
    page: DrillThroughPageInfo
    drill_mode: str = Field(description='"hierarchy" or "leaf"')
    drill_dimension: DrillDimensionOut | None = None
    hierarchy_path: list[HierarchyPathEntryOut] = Field(default_factory=list)
    drillable_hierarchies: list[DrillableHierarchyOut] = Field(default_factory=list)
    fact_table: str | None = Field(
        default=None,
        description="Physical source fact table name, visible to model authors.",
    )
    route_type: str = ""
    reason: str = ""
    cache_status: Literal["cache_hit"] | None = None
    freshness: ResultFreshness | None = None
    truncated: bool = False
    execution_ms: int = 0
    bytes_processed: int = 0
    rows_returned: int = 0
    # Bug-8453 / R4 finding 3: the drill grid is RLS-filtered like any other
    # routed read, so it needs the same denial channel -- an empty detail grid
    # must be distinguishable from "you may not see any of these rows".
    # Sourced from the /execute response this handler already consumes.
    security_rules_applied: list[str] = []


class DrillOptionsResponse(BaseModel):
    hierarchies: list[DrillableHierarchyOut]


# ---------------------------------------------------------------------------
# Shared identity + persona gate for BOTH drill endpoints
# ---------------------------------------------------------------------------


@dataclass
class _DrillScope:
    model: Model
    persona: Any | None
    hierarchy_ids: set[str]
    dimension_names: frozenset[str]


async def _resolve_drill_scope(
    db: AsyncSession,
    *,
    measure_id: UUID,
    current_user: CurrentUser,
    persona_current_user: CurrentUser,
    principal: Principal,
    requested_scope: DrillThroughRequest,
    simulation_operation: str,
) -> _DrillScope:
    measure_model_id = (await db.execute(
        select(Measure.model_id).where(Measure.id == measure_id)
    )).scalar_one_or_none()
    if measure_model_id is None:
        # A published measure can still be drilled after it was removed from
        # the draft. This lookup only locates its model; authorization and
        # the pinned field surface still decide what the caller can see.
        measure_model_id = (await db.execute(
            select(Model.id)
            .join(ModelVersion, (ModelVersion.id == Model.deployed_version_id)
                  & (ModelVersion.model_id == Model.id))
            .where(ModelVersion.snapshot_json["measures"].contains([{"id": str(measure_id)}]))
        )).scalar_one_or_none()
    if measure_model_id is None:
        raise HTTPException(
            status_code=404,
            detail={"error_code": "MEASURE_NOT_FOUND", "detail": "Measure not found"},
        )
    model_id = str(measure_model_id)
    enforce_model_scope(current_user, model_id)
    model = await load_authorized_model(db, current_user, model_id=model_id, min_role="viewer")
    check_expected_deployment(model, requested_scope.expected_deployed_version_id)
    try:
        await require_deployed_shape(model, db)
    except DeployedSnapshotUnavailableError as exc:
        raise DeployedSnapshotConflict(str(exc)) from exc
    except ModelNotDeployedError as exc:
        raise HTTPException(
            status_code=409, detail={"error_code": "MODEL_NOT_DEPLOYED", "detail": str(exc)},
        ) from exc

    persona = await resolve_execution_persona(
        db, current_user=persona_current_user, model_id=model_id,
        requested_persona_id=requested_scope.persona_id,
    )
    if requested_scope.expect_base_persona and persona is not None:
        raise HTTPException(status_code=403, detail="Persona changed. Refresh the original result.")
    if isinstance(persona_current_user, SimulatedPersonaUser):
        await record_impersonation(
            db, actor=current_user, model_id=model.id, project_id=model.project_id,
            principal=principal,
            persona_id=persona.id if persona else None, operation=simulation_operation,
        )
    surface_options = dict(
        current_user=persona_current_user, model=model, persona=persona,
        model_persona=[f"{mid}:{pid}" for mid, pid in (requested_scope.model_personas or {}).items()],
        model_fact_groups=requested_scope.model_fact_groups,
    )
    surface, _ = await persona_field_surface(
        db, fact_group_id=requested_scope.fact_group_id, **surface_options,
    )
    if requested_scope.fact_group_id is None and not requested_scope.model_fact_groups and surface.grouping:
        # Carry the cell's unique governed fact group into its detail query.
        groups = [group.id for group in surface.grouping.fact_groups
                  if any(field.id == str(measure_id) for field in group.measures)]
        if len(groups) == 1:
            requested_scope.fact_group_id = groups[0]
            surface, _ = await persona_field_surface(db, fact_group_id=groups[0], **surface_options)

    if str(measure_id) not in surface.measures:
        raise persona_denied(
            object_kind="measure", object_name=str(measure_id),
            persona=persona, reason="measure_not_in_scope",
        )
    return _DrillScope(
        model=model, persona=persona, hierarchy_ids=set(surface.hierarchies),
        dimension_names=frozenset(surface.dimension_names),
    )


def _persona_identity_for_drill(
    current_user: CurrentUser,
    x_simulate_principal: str | None,
    x_simulate_roles: str | None,
    x_simulate_groups: str | None,
    x_simulate_claims: str | None,
):
    """Return ``(principal, persona_current_user)`` for a drill request.

    Bug-8363 fixed this for ``/drill-through``; Bug-8560 gives ``/drill-options``
    the identical resolution so the catalogue and the executor answer to the
    same identity. ``persona_current_user_for_principal`` carries ONLY the
    simulated roles, so simulate-as can never widen persona entitlement.
    """
    principal = resolve_principal(
        current_user, x_simulate_principal, x_simulate_roles,
        x_simulate_groups, x_simulate_claims,
    )
    simulated = simulate_headers_present(
        x_simulate_principal, x_simulate_roles, x_simulate_groups,
        x_simulate_claims,
    )
    return principal, persona_current_user_for_principal(
        current_user, principal, simulated=simulated,
    )


async def _validate_drill_predicates(
    body: DrillThroughRequest,
    db: AsyncSession,
    scope: _DrillScope,
    *,
    principal: Principal | None,
    current_user: CurrentUser,
) -> None:
    try:
        predicates = [
            compile_predicate(predicate.predicate_spec())
            for filters in (body.grouping_levels, body.filters, *body.grouping_alternatives)
            for predicate in filters
        ]
    except DrillPredicateError as exc:
        raise HTTPException(
            status_code=400, detail={"error_code": exc.error_code, "detail": str(exc)},
        ) from exc
    if not predicates:
        return

    # Bind every reference over the caller's governed model without reading rows.
    persona_id = str(scope.persona.id) if scope.persona is not None else None
    await _handle_explain(
        ExecuteRequest(
            model_id=str(scope.model.id),
            expected_deployed_version_id=body.expected_deployed_version_id,
            raw_query=probe_sql(scope.model.slug, [exp.Count(this=exp.Star())], predicates=predicates),
            protocol="jdbc",
            client_kind="drill",
            persona_id=persona_id,
            fact_group_id=body.fact_group_id,
            model_fact_groups=body.model_fact_groups,
            model_personas=body.model_personas,
            session_vars=body.session_vars,
            force_route="source",
        ),
        db, principal=principal, persona_id=persona_id, persona=scope.persona,
        current_user=current_user, include_trace=False,
    )


# ---------------------------------------------------------------------------
# /drill-options
# ---------------------------------------------------------------------------

@router.post(
    "/measures/{measure_id}/drill-options",
    response_model=DrillOptionsResponse,
)
async def drill_options(
    body: DrillThroughRequest,
    measure_id: UUID = Path(...),
    current_user: CurrentUser = Depends(require_capability("query")),
    x_simulate_principal: str | None = Header(default=None, alias="X-Tessallite-Simulate-Principal"),
    x_simulate_roles: str | None = Header(default=None, alias="X-Tessallite-Simulate-Roles"),
    x_simulate_groups: str | None = Header(default=None, alias="X-Tessallite-Simulate-Groups"),
    x_simulate_claims: str | None = Header(default=None, alias="X-Tessallite-Simulate-Claims"),
) -> DrillOptionsResponse:
    # Bug-8560 (audit row A34): accept the same four simulate-as headers
    # ``/drill-through`` accepts and resolve the persona against the same
    # identity. Without this the catalogue was computed from the REAL admin's
    # persona while the executor enforced the SIMULATED user's — the preview
    # offered a drill the next call refused.
    principal, _persona_current_user = _persona_identity_for_drill(
        current_user, x_simulate_principal, x_simulate_roles,
        x_simulate_groups, x_simulate_claims,
    )
    async for db in get_tenant_db(current_user.tenant_id):
        scope = await _resolve_drill_scope(
            db,
            measure_id=measure_id,
            current_user=current_user,
            persona_current_user=_persona_current_user,
            principal=principal,
            requested_scope=body,
            simulation_operation="drill_options",
        )

        try:
            await _validate_drill_predicates(
                body, db, scope, principal=principal, current_user=_persona_current_user,
            )
            drillable = await resolve_drill_options(
                measure_id=measure_id,
                grouping_levels=[g.predicate_spec() for g in body.grouping_levels],
                db=db, model=scope.model,
                visible_dimension_names=scope.dimension_names,
            )
        except (DrillPredicateError, DrillSemanticError) as exc:
            raise HTTPException(status_code=400, detail={"error_code": exc.error_code, "detail": str(exc)})

        # The catalogue is narrowed by the SAME function the executor narrows
        # its step-down candidates with, so nothing offered here is unreachable.
        visible = filter_drillable_by_persona(
            drillable, scope.hierarchy_ids, empty_is_unrestricted=False,
        )
        return DrillOptionsResponse(hierarchies=[_hierarchy_out(h) for h in visible])


# ---------------------------------------------------------------------------
# /drill-through
# ---------------------------------------------------------------------------

@router.post(
    "/measures/{measure_id}/drill-through",
    response_model=DrillThroughResponse,
)
async def drill_through(
    body: DrillThroughRequest,
    measure_id: UUID = Path(...),
    current_user: CurrentUser = Depends(require_capability("query")),
    x_simulate_principal: str | None = Header(default=None, alias="X-Tessallite-Simulate-Principal"),
    x_simulate_roles: str | None = Header(default=None, alias="X-Tessallite-Simulate-Roles"),
    x_simulate_groups: str | None = Header(default=None, alias="X-Tessallite-Simulate-Groups"),
    x_simulate_claims: str | None = Header(default=None, alias="X-Tessallite-Simulate-Claims"),
    request: Request = None,
) -> DrillThroughResponse:
    await check_rate_limit(current_user, gateway_request=request)
    # Bug-8363 (Bug-8301 class): drill-through already applies the SIMULATED
    # principal for row security, but resolved the persona against the REAL
    # (privileged admin) caller — so an admin previewing "what does this
    # restricted user see" got the user's ROW filter with the ADMIN's persona
    # entitlement: no persona-CLS, no measure/hierarchy allow-list, no persona
    # default filters. The preview showed drill rows the simulated user could
    # never reach. Resolve the persona against the simulated identity, exactly
    # as /execute and /explain do. persona_current_user_for_principal carries
    # ONLY the simulated roles, so this can never ESCALATE: a simulated viewer
    # gets viewer persona entitlement, not the admin's.
    # Bug-8560: /drill-options now shares this resolution, so the catalogue and
    # this executor always answer to the same identity.
    principal, _persona_current_user = _persona_identity_for_drill(
        current_user, x_simulate_principal, x_simulate_roles,
        x_simulate_groups, x_simulate_claims,
    )
    async for db in get_tenant_db(current_user.tenant_id):
        scope = await _resolve_drill_scope(
            db,
            measure_id=measure_id,
            current_user=current_user,
            persona_current_user=_persona_current_user,
            principal=principal,
            requested_scope=body,
            simulation_operation="drill_through",
        )
        body.persona_id = str(scope.persona.id) if scope.persona is not None else None

        # An empty alternative makes the other branches redundant. Validate
        # them before building the SQL. Otherwise the execute bind sees every
        # predicate already.
        if any(not alternative for alternative in body.grouping_alternatives):
            await _validate_drill_predicates(
                body, db, scope, principal=principal, current_user=_persona_current_user,
            )

        result = await _handle_drill_through(
            measure_id, body, db,
            principal=principal,
            user_identity=current_user.email or "",
            tenant_id=current_user.tenant_id,
            scope=scope,
        )
        if not await may_disclose_physical_sql(
            db, current_user, project_id=scope.model.project_id, model_id=scope.model.id,
        ):
            result.fact_table = None
            result.reason = consumer_route_reason(
                result.route_type, result.reason, result.security_rules_applied,
                force_route=body.force_route,
            )
        return result


async def _handle_drill_through(
    measure_id: UUID,
    body: DrillThroughRequest,
    db: AsyncSession,
    *,
    principal=None,
    user_identity: str = "",
    tenant_id: str = "",
    scope: _DrillScope | None = None,
) -> DrillThroughResponse:
    _validate_force_route(body.force_route)
    projection = DrillProjection()
    hierarchy_uuid: UUID | None = None
    if body.hierarchy_id:
        try:
            hierarchy_uuid = UUID(body.hierarchy_id)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail={"error_code": "INVALID_HIERARCHY_ID", "detail": "Invalid hierarchy_id UUID"},
            )
        if scope is not None and str(hierarchy_uuid) not in scope.hierarchy_ids:
            raise persona_denied(
                object_kind="hierarchy", object_name=body.hierarchy_id,
                persona=scope.persona, reason="hierarchy_not_in_scope",
            )

    try:
        (
            sql,
            model_id_str,
            cursor_spec,
            effective_limit,
            drill_dim,
            drill_mode,
            hierarchy_path,
            drillable,
            fact_table,
            source_join_path,
        ) = await build_drill_sql(
            measure_id=measure_id,
            hierarchy_id=hierarchy_uuid,
            grouping_levels=[g.predicate_spec() for g in body.grouping_levels],
            **({"grouping_alternatives": [[g.predicate_spec() for g in alternative]
                                           for alternative in body.grouping_alternatives]}
               if body.grouping_alternatives else {}),
            filters=[f.predicate_spec() for f in body.filters],
            cursor=body.cursor,
            limit=body.limit,
            db=db,
            **({
                "model": scope.model,
                "allowed_hierarchy_ids": scope.hierarchy_ids,
                "empty_hierarchy_allowlist_is_unrestricted": False,
                "visible_dimension_names": scope.dimension_names,
            } if scope is not None else {}),
            override_agg=body.override_agg,
            tenant_id=tenant_id,
            security_context={
                "user_identity": getattr(principal, "user_identity", user_identity),
                "roles": sorted(getattr(principal, "roles", ()) or ()),
                "groups": sorted(getattr(principal, "groups", ()) or ()),
                "claims": dict(getattr(principal, "claims", {}) or {}),
                "persona_id": body.persona_id,
            },
            request_context={
                "force_route": body.force_route,
                **({"session_vars": body.session_vars} if body.session_vars else {}),
                **({
                    "fact_group_id": body.fact_group_id, "model_fact_groups": body.model_fact_groups,
                    "model_personas": body.model_personas,
                } if body.fact_group_id is not None or body.model_fact_groups or body.model_personas else {}),
            },
            detail_rows=body.detail_rows,
            projection=projection,
        )
    except DrillSemanticError as exc:
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
                if exc.error_code == "STALE_CURSOR"
                else status.HTTP_403_FORBIDDEN
                if exc.error_code == "DRILL_NO_COLUMN_AVAILABLE"
                else status.HTTP_400_BAD_REQUEST
            ),
            detail={"error_code": exc.error_code, "detail": str(exc)},
        )

    exec_request = ExecuteRequest(
        model_id=model_id_str,
        raw_query=sql,
        expected_deployed_version_id=body.expected_deployed_version_id,
        # protocol stays "jdbc" so the generated GROUP BY SQL is parsed with
        # strict JDBC syntax enforcement (see routes.ExecuteRequest.protocol).
        protocol="jdbc",
        # Bug-6430: label drill-through REST executions distinctly so telemetry
        # can tell this internal traffic apart from real BI JDBC traffic, which
        # previously logged as protocol="jdbc" with no client_kind.
        client_kind="drill",
        persona_id=body.persona_id,
        fact_group_id=body.fact_group_id, model_fact_groups=body.model_fact_groups,
        model_personas=body.model_personas,
        force_route=body.force_route,
        # Wave C #11 / B1: scope the drill detail query by the Execute's declared
        # XMLA <Parameters>, exactly as the main /execute path does. _handle_execute
        # resolves these through apply_parameters() into parameterised
        # row-security / default filters.
        session_vars=body.session_vars,
    )

    async def execute(request: ExecuteRequest):
        return await _handle_execute(
            request,
            db,
            user_identity=user_identity,
            principal=principal,
            persona_id=body.persona_id,
            tenant_id=tenant_id,
            drill_join_path_ids=source_join_path,
            drill_detail_rows=drill_mode == "leaf",
        )

    probe_missing = False
    try:
        # The governed lookahead bypasses the result cache and retains the
        # source byte cap. Never publish a speculative row or cache it.
        with member_lookahead(extra_row=projection.needs_extra_row) if projection.visible_window_sql else nullcontext():
            try:
                exec_response = await execute(exec_request)
            except HTTPException as exc:
                if not (projection.visible_window_sql and exc.status_code == 413
                        and isinstance(exc.detail, dict) and exc.detail.get("error_type") == "result_too_large"):
                    raise
                # A large probe may not fit. Retry only the visible window
                # through the same binding and security path.
                exec_response = await execute(exec_request.model_copy(update={"raw_query": projection.visible_window_sql}))
                probe_missing = len(exec_response.rows) == effective_limit
    except HTTPException:
        raise
    except Exception as exc:
        # Bug-8809 (same defect class as the 403 leak, lower severity): this
        # catches EVERY untyped failure of the execute pipeline — a driver
        # error naming the physical table, a generation-guard message carrying
        # ``(schema=... table=...)``, a rewriter assertion quoting the rewritten
        # SQL — and used to return ``str(exc)`` verbatim to a caller that may be
        # an embed session. ``shared/error_sanitizer.py`` now returns a fixed
        # message for any error we did not author, so it would be safe here
        # too; this route keeps its own structured ``error_code`` contract
        # because drill-through clients branch on that code. Either way the
        # caller gets the fact and the log gets the cause.
        logger.exception("drill-through execution failed: %s", exc)
        raise HTTPException(
            status_code=502,
            detail={
                "error_code": "drill_execution_failed",
                "detail": (
                    "The drill-through query could not be executed. The "
                    "failure has been logged; ask an administrator to check "
                    "the query-router service log."
                ),
            },
        )

    # F-019-17 — pagination composes correctly with row security.
    # The drill SQL embeds ``LIMIT effective_limit+1`` after its scoped keyset
    # continuation predicate. Row security is applied by the
    # execute pipeline via per-scan WHERE injection (`router._inject_security_where`),
    # which ANDs the security predicate into the SAME SELECT that scans the
    # physical table — *before* GROUP BY / keyset / LIMIT (Bug-915). So
    # `exec_response.rows` are already the persona-allowed rows, capped at
    # effective_limit+1: `has_more` keys on the post-security count, the page is
    # a full page of *allowed* rows, and no allowed row beyond the window is
    # unreachable. (The pre-F-007-01 outer-wrap shape, where LIMIT ran before
    # the filter, is gone — see router._inject_security_where.)
    all_rows = exec_response.rows
    has_more = probe_missing or len(all_rows) > effective_limit or getattr(exec_response, "truncated", False)
    if has_more:
        all_rows = all_rows[:effective_limit]

    # Bug-8048: a continuation token is minted only from the complete unique
    # order key of the final visible row. If leaf metadata exposes no
    # projectable PK tail, continuing would risk skipped or repeated rows, so
    # no token is minted. Bug-9000: the bounded first page is still returned
    # (``has_more`` true, ``next_cursor`` absent) instead of a 409, so an
    # Excel "Show Details" on such a model shows the first rows with the
    # gateway's "Result truncated" warning rather than failing outright.
    # An order value with no exact typed cursor form is answered the same way:
    # the bounded page, without a token that could not continue exactly.
    can_continue = has_more and not probe_missing and cursor_spec.stable
    try:
        current_cursor = body.cursor or cursor_spec.encode()
        try:
            next_cursor = (
                cursor_spec.encode(all_rows[-1]) if can_continue and all_rows else None
            )
        except CursorValidationError as exc:
            if exc.code not in {UNSUPPORTED_CURSOR_VALUE, "CURSOR_TOO_LARGE", "UNSTABLE_CURSOR_VALUE"}:
                raise
            next_cursor = None
    except CursorValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": exc.code, "detail": str(exc)},
        ) from exc

    measure_column = projection.measure_column
    if measure_column in exec_response.columns:
        # Cursors above carry the original typed values.
        all_rows = encode_dimension_values(all_rows, set(exec_response.columns) - {measure_column})
    else:
        measure_column = None
    model = scope.model if scope else None
    persona = scope.persona if scope else None
    return DrillThroughResponse(
        project_id=str(model.project_id) if model else None,
        model_id=exec_request.model_id,
        model_name=getattr(model, "display_name", None),
        persona_id=exec_request.persona_id,
        persona_name=getattr(persona, "name", None),
        complete=not has_more,
        columns=exec_response.columns,
        rows=all_rows,
        column_types=projection.column_types,
        measure_column=measure_column,
        page=DrillThroughPageInfo(
            cursor=current_cursor,
            next_cursor=next_cursor,
            has_more=has_more,
        ),
        drill_mode=drill_mode,
        drill_dimension=_dim_out(drill_dim) if drill_dim else None,
        hierarchy_path=[_path_out(p) for p in hierarchy_path],
        drillable_hierarchies=[_hierarchy_out(h) for h in drillable],
        fact_table=fact_table,
        route_type=exec_response.route_type,
        reason=getattr(exec_response, "reason", ""),
        cache_status=getattr(exec_response, "cache_status", None),
        freshness=getattr(exec_response, "freshness", None),
        truncated=probe_missing or getattr(exec_response, "truncated", False),
        execution_ms=exec_response.execution_ms,
        bytes_processed=exec_response.bytes_processed,
        rows_returned=len(all_rows),
        security_rules_applied=list(
            getattr(exec_response, "security_rules_applied", None) or []
        ),
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _hierarchy_out(h: DrillableHierarchy) -> DrillableHierarchyOut:
    return DrillableHierarchyOut(
        hierarchy_id=str(h.hierarchy_id),
        hierarchy_name=h.hierarchy_name,
        current_level_name=h.current_level_name,
        next_level_name=h.next_level_name,
    )


def _dim_out(d: DrillDimension) -> DrillDimensionOut:
    return DrillDimensionOut(
        id=str(d.id),
        name=d.name,
        display_name=d.display_name,
    )


def _path_out(p: HierarchyPathEntry) -> HierarchyPathEntryOut:
    return HierarchyPathEntryOut(
        level_name=p.level_name,
        dimension_name=p.dimension_name,
        value=p.value,
    )
