"""
Headless REST API — JSON-in, JSON-out query endpoint for non-SQL integrations.

POST /query         — resolve measure/dimension names, build SQL, execute, return rows
GET  /models        — list models accessible to the caller
GET  /models/{id}   — read the published summary within a project
GET  /models/{id}/measures   — list measures in a model (persona-scoped)
GET  /models/{id}/dimensions — list dimensions in a model (persona-scoped)
GET  /models/{id}/hierarchies — list hierarchies (deployed snapshot; persona-scoped)
GET  /models/{id}/joins       — list joins (deployed snapshot; persona-scoped)

Filters follow the canonical operator contract in
``src.api.filter_contract`` (shared verbatim with /plugin/execute).
Execution goes through the same observed pipeline as /execute
(``routes.execute_with_observation``): persona/CLS gate, row security
via Principal, security audits, QueryLog/QueryMissLog, metrics, audit.
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import asdict, replace
from typing import Any, Optional

from src.api.query_route import QueryRoute

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from shared.auth.middleware import CurrentEmbedUser, CurrentUser, enforce_model_scope, require_capability
from shared.auth.project_access import (
    ensure_project_model_access,
    load_authorized_model,
    load_user_bindings,
)
from shared.db.models import Model
from shared.db.session import get_tenant_db
from shared.schemas.measure_kinds import default_aggregation
from shared.security import Principal, RowSecurityCompileError
from src.api._sql_disclosure import (
    may_disclose_physical_sql,
    project_route_diagnostics,
    row_security_misconfigured_detail,
)
from src.api.error_detail import client_bind_error_detail
from src.api.filter_contract import (
    SemanticFilter,
    SemanticMeasureFilter,
    StrictModel,
    build_logical_filters,
    build_logical_measure_filters,
    canonical_raw_query,
    normalize_order_by,
    paging_order,
    project_ids_match,
    semantic_fingerprint,
    validate_uuid_id,
)
from src.api.field_surface_key import principal_hash
from src.api.measure_values import coerce_measure_values, encode_dimension_values
from src.api.rate_limit import check_rate_limit as _check_rate_limit
from src.api.query_contracts import DeployedSnapshotConflict
from src.api.query_contracts import FieldSurface, RowSecurityNarrowingReport, WireResultRows
from src.api.governed_query import GovernedPreparationError, _prepare_governed_stages
from src.api.query_contracts import _result_security_scope, _security_rule_ids
from src.api.query_failure_log import _log_preexec_failure
from src.api.query_observation import execute_with_observation
from src.api.result_column_roles import _execute_dimension_types

from src.ir.logical_query import (
    DeployedSnapshotUnavailableError,
    LogicalFilter,
    LogicalMeasurePredicate,
    LogicalQuery,
    ModelNotDeployedError,
    SemanticBindingError,
    set_history_text,
)
from src.logging.query_logger import authenticated_query_actor
from src.routing.router import route_query
from src.api.field_surface import persona_field_surface
from src.security.persona_gate import resolve_execution_persona
from src.semantic.snapshot_resolver import DeployedShape, require_deployed_shape


router = APIRouter(route_class=QueryRoute, prefix="/api/v1/headless", tags=["headless"])


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

# Canonical filter contract (F-027-03): shared with /plugin/execute.
HeadlessFilter = SemanticFilter

_HEADLESS_MAX_LIMIT = 100_000


class HeadlessOrderBy(StrictModel):
    field: str
    direction: str = "asc"


class HeadlessQueryRequest(StrictModel):
    # F-027-01: strict — an unknown/misspelled field (``dimentions``,
    # ``filterz``, ``persona``, ``limt`` ...) is a 422 naming the field,
    # never silently dropped into a default (which would turn a filtered /
    # grouped request into an unfiltered grand total).
    project_id: str
    model_id: str
    measures: list[str]
    dimensions: list[str] = Field(default_factory=list)
    filters: list[HeadlessFilter] = Field(default_factory=list)
    # The add-in's grouped-value predicate contract, shared verbatim.
    measure_filters: list[SemanticMeasureFilter] = Field(default_factory=list)
    limit: Optional[int] = Field(default=None, ge=1)
    offset: Optional[int] = Field(default=None, ge=0)
    order_by: list[HeadlessOrderBy] = Field(default_factory=list)
    # F-027-05: voluntary persona pick. Resolution follows the platform
    # audience matrix (embed-locked personas always win; single-assigned
    # users are auto-locked; multi-assigned users must pick).
    persona_id: Optional[str] = None


class HeadlessRouteTrace(BaseModel):
    """Route type and explanation, with artifact IDs for model authors."""

    route_type: str
    reason: str
    aggregate_id: Optional[str] = None
    pocket_id: Optional[str] = None


class HeadlessColumnDescriptor(BaseModel):
    """Bug-8159: a typed descriptor for each column in the result page.

    ``HeadlessQueryResponse.columns`` is a bare ``list[str]`` — the ordered
    output column names only — which forces a headless client to guess whether
    a given column is a measure or a dimension, and gives it no display label
    or time-axis flag. ``column_descriptors`` carries that typing alongside
    ``columns`` (which is retained verbatim for wire back-compat), derived from
    the bound query's resolved measures/dimensions. A result column with no
    matching semantic field (e.g. an injected caption column) is reported with
    ``kind="unknown"`` rather than dropped, so the descriptor list always lines
    up one-to-one with ``columns``.
    """

    name: str
    # "measure" | "dimension" | "unknown"
    kind: str
    display_name: Optional[str] = None
    # dimension-only: True when the column is a time/date axis (matches the
    # ``is_time_dim`` flag exposed by ``/models/{id}/dimensions``).
    is_time_dim: bool = False
    data_type: Optional[str] = None
    # measure-only: the default aggregation (sum/avg/...); None for dimensions.
    aggregation: Optional[str] = None


class HeadlessQueryResponse(RowSecurityNarrowingReport):
    columns: list[str]
    # Bug-8159: typed, order-aligned descriptors for the columns above.
    column_descriptors: list[HeadlessColumnDescriptor] = []
    rows: WireResultRows
    # F-027-15: this is the row count of the RETURNED PAGE, not the total
    # matching-row count (the API does not run a separate COUNT(*)). Named
    # ``page_row_count`` and documented as such; ``total_rows`` is retained
    # as a deprecated alias for wire back-compat and carries the same value.
    page_row_count: int
    total_rows: int
    # Bug-7998 / F-027-02 [CRITICAL]: explicit completeness contract. The
    # server enforces a hard row cap; without a completeness marker a capped
    # extract could be published as the whole dataset (silent business-data
    # loss). ``row_limit`` is the effective cap applied to THIS request;
    # ``has_more`` is True when at least one more row matched beyond the cap
    # (detected by fetching cap+1 and trimming); ``complete`` is its inverse.
    #
    # SCOPE (R6 finding 4): ``complete`` answers ONE question -- "did the row
    # cap withhold anything?" -- and answers it identically on every surface
    # that publishes it (here and ``/api/v1/plugin/execute``). It is NOT a
    # statement that the caller was permitted to see everything: a row-security
    # deny-all returns zero rows with ``complete=True`` because the cap
    # withheld nothing. Whether row security withheld anything is a SEPARATE
    # question answered by ``security_rules_applied`` below. Do not overload
    # this field with that signal -- one field, one meaning, same on both
    # surfaces, so a consumer never has to branch per surface.
    row_limit: int
    has_more: bool
    complete: bool
    # Bug-8453 / R5 finding F1: the row-security rule ids the router applied to
    # THIS execution, carrying the ``__deny_all__`` sentinel when row security
    # denied every row. This route is a customer-facing API that runs
    # route_query with the caller's principal, so RLS applies -- and without
    # this field a denial came back as ``rows: [], complete: true``, i.e. the
    # completeness contract two fields above ACTIVELY ASSERTING that an empty
    # set is the whole dataset. That is the Bug-8453 defect with an
    # authoritative "this is all of it" attached to it. Rule IDS only, never
    # predicate SQL. Consumers: classify with the shared execute contract.
    security_rules_applied: list[str] = []
    # F-027-15: page-aware identifier. The id now folds in limit / offset /
    # order_by so two different result pages of the same semantic query get
    # DIFFERENT ids — callers using it as a result-cache key no longer
    # mis-key pages. (The QueryLog/miss-log fingerprint stays semantic-only
    # so miss dedup still groups pages of one query.)
    query_id: str
    # Bug-7409: route trace so headless callers can see how the query was
    # served (aggregate/pocket/source), matching the plugin surface.
    route: Optional[HeadlessRouteTrace] = None
    # Phase 2: durable runtime evidence ID.  It is only a locator; callers
    # must still pass the same tenant/project/model authorization to retrieve
    # the receipt.
    receipt_id: Optional[str] = None
    # Bug-10450: side-by-side totals are several governed answers, one receipt each.
    part_receipt_ids: Optional[list[str]] = None


class HeadlessMeasureInfo(BaseModel):
    id: str
    name: str
    display_name: Optional[str] = None
    description: Optional[str] = None
    format: Optional[str] = None
    aggregation_type: str
    variant_kind: Optional[str] = None


class HeadlessDimensionInfo(BaseModel):
    id: str
    name: str
    display_name: Optional[str] = None
    description: Optional[str] = None
    is_time_dim: bool = False
    data_type: Optional[str] = None



class HeadlessHierarchyInfo(BaseModel):
    """P5.1 catalogue: hierarchy summary from the deployed snapshot."""

    id: str
    name: str
    type: Optional[str] = None
    dimension_kind: Optional[str] = None
    description: Optional[str] = None
    level_count: int = 0
    level_names: list[str] = Field(default_factory=list)


class HeadlessJoinInfo(BaseModel):
    """P5.1 catalogue: join edge from the deployed snapshot."""

    id: str
    join_type: str
    cardinality: Optional[str] = None
    population_participation: Optional[str] = None
    left_table_id: Optional[str] = None
    right_table_id: Optional[str] = None
    left_column_id: Optional[str] = None
    right_column_id: Optional[str] = None
    left_column_name: Optional[str] = None
    right_column_name: Optional[str] = None


class HeadlessModelInfo(BaseModel):
    id: str
    project_id: str
    slug: str
    display_name: str
    description: Optional[str] = None
    # Bug-5973 / F-027-04: deployment status so clients know which models
    # are queryable. Only deployed models are returned by default; this
    # field is always True in the current contract (undeployed models are
    # filtered out) but is retained for forward-compatibility and client
    # introspection.
    deployed: bool = True


# ---------------------------------------------------------------------------
# Query endpoint
# ---------------------------------------------------------------------------

@router.post("/query", response_model=HeadlessQueryResponse)
async def headless_query(
    body: HeadlessQueryRequest,
    response: Response,
    current_user: CurrentUser = Depends(require_capability("query")),
) -> HeadlessQueryResponse:
    # Bug-6381: validate ids at the boundary so a malformed (non-UUID)
    # project_id/model_id returns a clean 400 rather than a 500 from the
    # downstream UUID parse in shared.auth.project_access.
    validate_uuid_id(body.model_id, field_name="model_id")
    validate_uuid_id(body.project_id, field_name="project_id")
    enforce_model_scope(current_user, body.model_id)
    remaining = await _check_rate_limit(current_user)
    response.headers["X-RateLimit-Remaining"] = str(remaining)

    if not body.measures:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="At least one measure is required.",
        )

    filters = build_logical_filters(body.filters)
    measure_filters = build_logical_measure_filters(body.measure_filters)
    # F-027-17: order-by direction validation is the shared contract helper
    # (same outcomes as before: invalid direction -> 422).
    order_by = paging_order(normalize_order_by(body.order_by), body.dimensions, body.offset)
    # Semantic fingerprint (page-independent) — feeds QueryLog / miss-log
    # dedup so pages of one query group together.
    fingerprint = _compute_fingerprint(body, filters=filters, measure_filters=measure_filters)
    page_identity = _page_identity(body, filters, measure_filters, order_by)

    effective_limit = min(body.limit, _HEADLESS_MAX_LIMIT) if body.limit else _HEADLESS_MAX_LIMIT

    # Bug-7998 / F-027-02: fetch ONE extra row so we can tell whether the
    # result was truncated by the cap. The engine simply executes whatever
    # LIMIT it is handed; we trim the probe row before returning and report
    # completeness explicitly. probe_limit is the SQL LIMIT actually run.
    probe_limit = effective_limit + 1

    logical_query = LogicalQuery(
        model_id=body.model_id,
        protocol="headless",
        # B10 round-1 finding 3: QueryLog.raw_query was empty for this
        # seam — query history showed blank previews. Log the canonical
        # semantic payload instead (compact JSON, size-capped).
        raw_query=canonical_raw_query(
            measures=body.measures,
            dimensions=body.dimensions,
            filters=body.filters,
            measure_filters=body.measure_filters,
            order_by=order_by,
            limit=body.limit,
            offset=body.offset,
        ),
        requested_measures=body.measures,
        requested_dimensions=body.dimensions,
        filters=filters,
        measure_filters=measure_filters,
        grain=list(body.dimensions),
        order_by=order_by,
        limit=probe_limit,
        offset=body.offset or 0,
        query_fingerprint=fingerprint,
    )

    with authenticated_query_actor(
        current_user.email or current_user.user_id,
        account_id=current_user.account_id,
        display_identity=getattr(current_user, "display_identity", None),
    ):
        async for db in get_tenant_db(current_user.tenant_id):
            authorized_model = await load_authorized_model(
                db,
                current_user,
                model_id=body.model_id,
                project_id=body.project_id,
                min_role="viewer",
            )
            # Lane 4: composite measures and separate-group measures are answered
            # by the composed execute path (same governed path as JDBC/XMLA).
            # Measure predicates bind only on the single-group path, as on the add-in.
            from src.api.composed_delegation import composed_result_measures, execute_composed, needs_composition

            if not measure_filters and await needs_composition(db, body.model_id, logical_query):
                from src.semantic.snapshot_resolver import resolve_deployed_shape

                shape = await resolve_deployed_shape(authorized_model, db)
                answer, resolved_persona_id = await execute_composed(
                    db, model=authorized_model, shape=shape,
                    persona_id=body.persona_id, measures=body.measures,
                    dimensions=body.dimensions, filters=filters, order_by=order_by,
                    limit=probe_limit, offset=body.offset, current_user=current_user,
                    client_kind="headless",
                )
                entitled = await may_disclose_physical_sql(
                    db, current_user, project_id=authorized_model.project_id, model_id=authorized_model.id,
                )
                scoped_page_id = _scoped_page_id(
                    page_identity, current_user, resolved_persona_id,
                    answer._result_security_scope, answer.security_rules_applied,
                    entitled=entitled,
                )
                return _query_response(
                    columns=answer.columns, rows=answer.rows,
                    measures=composed_result_measures(shape, answer.columns, body.measures),
                    dimensions=answer._composed_dimensions,
                    column_types=answer.column_types,
                    effective_limit=effective_limit, page_id=scoped_page_id,
                    security_rules_applied=answer.security_rules_applied,
                    route=HeadlessRouteTrace(
                        route_type=answer.route_type,
                        **project_route_diagnostics(
                            answer, answer.security_rules_applied, entitled=entitled,
                            period_cells_route=answer._period_cells_route,
                        ),
                    ),
                    receipt_id=answer.receipt_id,
                    part_receipt_ids=answer.part_receipt_ids,
                )
            # F-027-05: persona resolution + allow-list gate + default-filter
            # merge — same audience matrix as /execute and /plugin/execute.
            persona = await resolve_execution_persona(
                db,
                current_user=current_user,
                model_id=body.model_id,
                requested_persona_id=body.persona_id,
            )

            # Bug-7674: persist a QueryLog error row for pre-execution failures
            # (bind / project-scope / persona-gate / route rejection) that raise
            # before execution. Execution-boundary failures self-mark (already
            # logged by execute_with_observation) and are skipped to avoid a
            # double row.
            _preexec_start = time.monotonic()
            try:
                async def after_bind(bound, _persona):
                    # The JSON history preview is not SQL; restore it after binding
                    # the validated structured request over the persona surface.
                    set_history_text(bound.logical_query, logical_query.raw_query)
                    if not project_ids_match(getattr(bound.model, "project_id", None), body.project_id):
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="Model does not belong to the specified project",
                        )

                principal = Principal.from_current_user(current_user)
                try:
                    prepared = await _prepare_governed_stages(
                        replace(logical_query, raw_query=""), db, model_id=body.model_id,
                        principal=principal, persona=persona,
                        after_bind=after_bind,
                    )
                except GovernedPreparationError as failure:
                    e = failure.cause
                    if failure.stage == "bind":
                        if isinstance(e, ModelNotDeployedError):
                            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
                        if isinstance(e, DeployedSnapshotUnavailableError):
                            raise DeployedSnapshotConflict(str(e)) from e
                        if isinstance(e, SemanticBindingError):
                            raise HTTPException(
                                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                                detail=client_bind_error_detail(e),
                            ) from e
                    if failure.stage == "fact_group":
                        if isinstance(e, RowSecurityCompileError):
                            raise HTTPException(
                                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                                detail=row_security_misconfigured_detail(
                                    e, surface="/api/v1/headless/query",
                                ),
                            ) from e
                        if isinstance(e, SemanticBindingError):
                            raise HTTPException(
                                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                                detail=client_bind_error_detail(e),
                            ) from e
                    raise e
                bound, persona, compiled_rls = prepared.bound, prepared.persona, prepared.compiled_rls
                try:
                    decision = await route_query(
                        bound, db, principal=principal, persona=persona,
                        row_security=compiled_rls,
                    )
                except RowSecurityCompileError as e:
                    # F-007-04: fail closed with a typed error on a misconfigured
                    # row-security rule rather than a generic 500.
                    # Bug-8809: the compiler message names the dimension path /
                    # rule id / mapping table. Logged, never published — this
                    # surface accepts embed credentials.
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=row_security_misconfigured_detail(
                            e, surface="/api/v1/headless/query",
                        ),
                    )
                except DeployedSnapshotUnavailableError as e:
                    # Bug-7981: the same condition can now surface at the REWRITE
                    # stage (the join-graph loader fails closed when the pinned
                    # deployed snapshot carries no physical graph). It is still a
                    # temporarily unusable deployment, not a bad query, so it must
                    # map to a typed conflict like the bind-stage catch above. This
                    # catch MUST precede ValueError (its ancestor class).
                    raise DeployedSnapshotConflict(str(e))
                except ValueError as e:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=client_bind_error_detail(e),
                    ) from e

                # F-027-01 / F-030-01: execute through the shared observed
                # pipeline (security audits, execution with source fallback,
                # QueryLog/QueryMissLog, metrics, audit record) — the same
                # machinery /execute uses, not a parallel shortcut.
                # Bug-5813: tag client_kind="headless" so telemetry/observability
                # can distinguish headless queries from other sources (previously
                # omitted, leaving a null client attribution).
                try:
                    rows, _bytes_processed, columns, _source, _elapsed_ms, decision = (
                        await execute_with_observation(
                            bound=bound,
                            decision=decision,
                            db=db,
                            user_identity=current_user.email,
                            tenant_id=current_user.tenant_id,
                            persona=persona,
                            client_kind="headless",
                        )
                    )
                except HTTPException as _exec_exc:
                    _exec_exc._tessallite_failure_logged = True  # type: ignore[attr-defined]
                    raise
            except HTTPException as _exc:
                if not getattr(_exc, "_tessallite_failure_logged", False):
                    await _log_preexec_failure(
                        db,
                        current_user.email,
                        current_user.tenant_id,
                        logical_query.raw_query,
                        "headless",
                        _exc,
                        _preexec_start,
                        persona_id=persona.id if persona is not None else None,
                        client_kind="headless",
                    )
                raise

            rule_ids = _security_rule_ids(decision)
            entitled = await may_disclose_physical_sql(
                db, current_user, project_id=authorized_model.project_id, model_id=authorized_model.id,
            )
            security_scope = _result_security_scope(
                model=bound.model, persona=persona, compiled=compiled_rls,
                fact_group_id=getattr(bound.logical_query, "composed_fact_group_id", None),
            )
            return _query_response(
                columns=columns, rows=rows,
                measures={m.name: m for m in bound.resolved_measures},
                dimensions=bound.resolved_dimensions,
                column_types=await _execute_dimension_types(bound, columns, db),
                effective_limit=effective_limit,
                page_id=_scoped_page_id(
                    page_identity, current_user,
                    str(persona.id) if getattr(persona, "id", None) is not None else None,
                    security_scope, rule_ids, entitled=entitled,
                ),
                security_rules_applied=rule_ids,
                route=HeadlessRouteTrace(
                    route_type=str(decision.route_type),
                    **project_route_diagnostics(decision, rule_ids, entitled=entitled),
                ),
                receipt_id=decision.receipt_id,
            )


# ---------------------------------------------------------------------------
# Metadata endpoints
# ---------------------------------------------------------------------------

async def _published_shape(db: Any, model: Model) -> DeployedShape:
    try:
        return await require_deployed_shape(model, db)
    except DeployedSnapshotUnavailableError as exc:
        raise DeployedSnapshotConflict(str(exc)) from exc
    except ModelNotDeployedError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


async def _bound_metadata(
    db: Any, current_user: CurrentUser, model_id: str, persona_id: str | None,
) -> tuple[DeployedShape, FieldSurface]:
    model = await load_authorized_model(db, current_user, model_id=model_id, min_role="viewer")
    shape = await _published_shape(db, model)
    persona = await resolve_execution_persona(
        db, current_user=current_user, model_id=model_id, requested_persona_id=persona_id,
    )
    surface, _ = await persona_field_surface(db, current_user=current_user, model=model, persona=persona)
    return shape, surface


def _model_info(model: Model, shape: DeployedShape) -> HeadlessModelInfo:
    return HeadlessModelInfo(
        id=str(model.id),
        project_id=str(model.project_id),
        slug=model.slug,
        display_name=shape.model_row.get("display_name") or model.slug,
        description=shape.model_row.get("description"),
    )


@router.get("/models", response_model=list[HeadlessModelInfo])
async def list_models(
    current_user: CurrentUser = Depends(require_capability("explore")),
    project_id: uuid.UUID | None = None,
) -> list[HeadlessModelInfo]:
    # F-027-14: fail-closed model scoping. An embed credential minted with an
    # explicit ``model_ids: []`` is scoped to ZERO models and must enumerate
    # nothing — matching ``enforce_model_scope`` (``is not None`` semantics).
    # Only an unset/None scope (no ``model_ids`` claim) is unrestricted.
    # Truthiness here would treat the empty list as "unrestricted" and leak
    # every model's id/slug/description to a deliberately zero-scoped token.
    embed_ids = None
    if isinstance(current_user, CurrentEmbedUser) and current_user.model_ids is not None:
        # Claims are stored lowercased (middleware ``_build_user_from_payload``);
        # compare lowercased model ids to stay consistent with the comparison.
        embed_ids = {str(mid).lower() for mid in current_user.model_ids}

    async for db in get_tenant_db(current_user.tenant_id):
        statement = select(Model)
        if project_id is not None:
            statement = statement.where(Model.project_id == project_id)
        result = await db.execute(statement)
        models = result.scalars().all()
        # Bug-6388: read the caller's bindings once, not once per model.
        bindings = await load_user_bindings(db, current_user.user_id, current_user=current_user)
        visible: list[HeadlessModelInfo] = []
        for m in models:
            if not m.deployed_version_id:
                continue
            if embed_ids is not None and str(m.id).lower() not in embed_ids:
                continue
            try:
                await ensure_project_model_access(
                    db,
                    current_user,
                    project_id=m.project_id,
                    model_id=m.id,
                    min_role="viewer",
                    bindings=bindings,
                )
            except HTTPException:
                continue
            try:
                shape = await require_deployed_shape(m, db)
            except DeployedSnapshotUnavailableError:
                continue
            visible.append(_model_info(m, shape))
        return visible


@router.get("/models/{model_id}", response_model=HeadlessModelInfo)
async def get_model(
    model_id: str,
    project_id: uuid.UUID,
    current_user: CurrentUser = Depends(require_capability("explore")),
) -> HeadlessModelInfo:
    enforce_model_scope(current_user, model_id, project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        model = await load_authorized_model(
            db, current_user, model_id=model_id, project_id=project_id, min_role="viewer",
        )
        return _model_info(model, await _published_shape(db, model))


@router.get("/models/{model_id}/measures", response_model=list[HeadlessMeasureInfo])
async def list_measures(
    model_id: str,
    current_user: CurrentUser = Depends(require_capability("explore")),
    persona_id: Optional[str] = Query(default=None),
) -> list[HeadlessMeasureInfo]:
    enforce_model_scope(current_user, model_id)
    async for db in get_tenant_db(current_user.tenant_id):
        shape, surface = await _bound_metadata(db, current_user, model_id, persona_id)
        bound_ids = set(surface.measures)
        return [
            HeadlessMeasureInfo(
                id=str(m.id),
                name=m.name,
                display_name=m.display_name,
                description=m.description,
                format=m.format,
                aggregation_type=default_aggregation(m),
                variant_kind=m.variant_kind,
            )
            for m in shape.measures
            if str(m.id) in bound_ids
        ]


@router.get("/models/{model_id}/dimensions", response_model=list[HeadlessDimensionInfo])
async def list_dimensions(
    model_id: str,
    current_user: CurrentUser = Depends(require_capability("explore")),
    persona_id: Optional[str] = Query(default=None),
) -> list[HeadlessDimensionInfo]:
    enforce_model_scope(current_user, model_id)
    async for db in get_tenant_db(current_user.tenant_id):
        shape, surface = await _bound_metadata(db, current_user, model_id, persona_id)
        bound_ids = set(surface.dimensions)
        return [
            HeadlessDimensionInfo(
                id=str(d.id),
                name=d.name,
                display_name=d.display_name,
                description=d.description,
                is_time_dim=bool(d.is_time_dim),
                data_type=shape.columns_by_id.get(str(d.source_column_id), {}).get("data_type"),
            )
            for d in shape.dimensions
            if str(d.id) in bound_ids
        ]


@router.get("/models/{model_id}/hierarchies", response_model=list[HeadlessHierarchyInfo])
async def list_hierarchies(
    model_id: str,
    current_user: CurrentUser = Depends(require_capability("explore")),
    persona_id: Optional[str] = Query(default=None),
) -> list[HeadlessHierarchyInfo]:
    enforce_model_scope(current_user, model_id)
    async for db in get_tenant_db(current_user.tenant_id):
        shape, surface = await _bound_metadata(db, current_user, model_id, persona_id)
        bound_ids = set(surface.hierarchies)
        items = []
        for row in shape.hierarchy_rows:
            hid = str(row.get("id") or "")
            if hid not in bound_ids:
                continue
            names = [level["name"] for level in row.get("levels") or [] if level.get("name")]
            items.append(HeadlessHierarchyInfo(
                id=hid,
                name=row.get("name") or "",
                type=row.get("type"),
                dimension_kind=row.get("dimension_kind"),
                description=row.get("description"),
                level_count=len(names),
                level_names=names,
            ))
        return items


@router.get("/models/{model_id}/joins", response_model=list[HeadlessJoinInfo])
async def list_joins(
    model_id: str,
    current_user: CurrentUser = Depends(require_capability("explore")),
    persona_id: Optional[str] = Query(default=None),
) -> list[HeadlessJoinInfo]:
    enforce_model_scope(current_user, model_id)
    async for db in get_tenant_db(current_user.tenant_id):
        shape, surface = await _bound_metadata(db, current_user, model_id, persona_id)
        bound_columns = set(surface.columns)
        model = await db.get(Model, uuid.UUID(str(model_id)))
        may_author = model is not None and await may_disclose_physical_sql(
            db, current_user, project_id=model.project_id, model_id=model.id,
        )
        items = []
        for row in shape.join_rows:
            join_id = str(row.get("id") or "")
            if join_id not in surface._join_ids:
                continue
            left = str(row.get("left_column_id") or "")
            right = str(row.get("right_column_id") or "")
            # A governed query can traverse keys it cannot project. List the
            # relationship while keeping those physical endpoint details private.
            # The physical tables and columns are authoring metadata: a visible
            # field does not entitle a viewer to its source column.
            expose_keys = may_author and left in bound_columns and right in bound_columns
            items.append(HeadlessJoinInfo(
                id=join_id,
                join_type=row.get("join_type") or "",
                cardinality=row.get("cardinality"),
                population_participation=row.get("population_participation"),
                left_table_id=(str(row.get("left_table_id") or "") or None) if expose_keys else None,
                right_table_id=(str(row.get("right_table_id") or "") or None) if expose_keys else None,
                left_column_id=left if expose_keys else None,
                right_column_id=right if expose_keys else None,
                left_column_name=shape.columns_by_id.get(left, {}).get("column_name") if expose_keys else None,
                right_column_name=shape.columns_by_id.get(right, {}).get("column_name") if expose_keys else None,
            ))
        return items


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------

def _query_response(
    *,
    columns: list[str],
    rows: list[dict[str, Any]],
    measures: dict[str, Any],
    dimensions: list[Any],
    effective_limit: int,
    page_id: str,
    security_rules_applied: list[str],
    route: HeadlessRouteTrace,
    receipt_id: str | None,
    part_receipt_ids: list[str] | None = None,
    column_types: dict[str, str] | None = None,
) -> HeadlessQueryResponse:
    has_more = len(rows) > effective_limit
    rows = coerce_measure_values(rows[:effective_limit], measures)
    # Measures stay JSON numbers; a whole-number member beyond 2^53 is sent as text.
    rows = encode_dimension_values(rows, set(columns) - measures.keys())
    return HeadlessQueryResponse(
        columns=columns,
        column_descriptors=_build_column_descriptors(columns, measures, dimensions, column_types),
        rows=rows,
        page_row_count=len(rows),
        total_rows=len(rows),
        row_limit=effective_limit,
        has_more=has_more,
        complete=not has_more,
        security_rules_applied=security_rules_applied,
        query_id=page_id[:16],
        route=route,
        receipt_id=receipt_id,
        part_receipt_ids=part_receipt_ids,
    )


def _build_column_descriptors(
    columns: list[str], measures_by_name: dict[str, Any], dimensions: list[Any],
    column_types: dict[str, str] | None = None,
) -> list[HeadlessColumnDescriptor]:
    """Bug-8159: map each output column name to a typed descriptor.

    Columns without a resolved measure or dimension keep an unknown descriptor
    so the list stays one-to-one with ``columns``.
    """
    dims_by_name = {d.name: d for d in dimensions}
    descriptors: list[HeadlessColumnDescriptor] = []
    for col in columns:
        if col in measures_by_name:
            m = measures_by_name[col]
            descriptors.append(
                HeadlessColumnDescriptor(
                    name=col,
                    kind="measure",
                    display_name=getattr(m, "display_name", None),
                    aggregation=default_aggregation(m),
                )
            )
        elif col in dims_by_name:
            d = dims_by_name[col]
            descriptors.append(
                HeadlessColumnDescriptor(
                    name=col,
                    kind="dimension",
                    display_name=getattr(d, "display_name", None),
                    is_time_dim=bool(getattr(d, "is_time_dim", False)),
                    data_type=(column_types or {}).get(col),
                )
            )
        else:
            descriptors.append(
                HeadlessColumnDescriptor(name=col, kind="unknown")
            )
    return descriptors


def _compute_fingerprint(
    body: HeadlessQueryRequest,
    filters: list[LogicalFilter] | None = None,
    measure_filters: list[LogicalMeasurePredicate] | None = None,
) -> str:
    # F-027-17: page-INDEPENDENT semantic fingerprint via the shared helper
    # (paging args deliberately omitted so pages of one query group for
    # QueryLog / miss-log dedup).
    return semantic_fingerprint(
        model_id=body.model_id,
        measures=body.measures,
        dimensions=body.dimensions,
        filters=body.filters if filters is None else filters,
        measure_filters=body.measure_filters if measure_filters is None else measure_filters,
    )


def _page_identity(
    body: HeadlessQueryRequest, filters: list[LogicalFilter],
    measure_filters: list[LogicalMeasurePredicate], order_by: list[tuple[str, str]],
) -> dict[str, Any]:
    """Identify a result page by its validated, executable request."""
    return {
        "model": body.model_id,
        "measures": body.measures,
        "dimensions": body.dimensions,
        "filters": [asdict(item) for item in filters],
        "measure_filters": [asdict(item) for item in measure_filters],
        "limit": body.limit,
        "offset": body.offset,
        "order_by": order_by,
    }


def _hash_page_identity(identity: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def _scoped_page_id(
    identity: dict[str, Any], user: CurrentUser, persona_id: str | None,
    security_scope: str | None, rule_ids: list[str], *, entitled: bool,
) -> str:
    # One answer identity on every route: the page, the caller, the persona and
    # the row-security scope. Mapping-table contents and other unproven
    # populations cannot identify a reusable result; those get an
    # execution-specific ID.
    return _hash_page_identity({
        **identity,
        "tenant": user.tenant_id,
        "user": user.user_id,
        "principal": principal_hash(Principal.from_current_user(user)),
        "persona": persona_id,
        "scope": security_scope or uuid.uuid4().hex,
        "rules": sorted(rule_ids),
        "disclose_sql": entitled,
    })
