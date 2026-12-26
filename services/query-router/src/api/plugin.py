"""
Plugin execution endpoint for the Excel add-in.

POST /api/v1/plugin/execute — accepts the plugin's semantic query JSON,
resolves persona, delegates to the standard bind → route → execute pipeline.
"""
from __future__ import annotations

import time
import json
from dataclasses import replace
from typing import Any, Literal, Optional
from uuid import uuid4

from src.api.query_route import QueryRoute

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth.middleware import (
    CurrentUser,
    enforce_model_scope,
    require_capability,
)
from shared.auth.project_access import load_authorized_model
from shared.db.session import get_tenant_db
from shared.schemas.domains.governance_advanced import NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL
from shared.result_members import ResultMembers, wire_column_members
from shared.schemas.measure_kinds import default_aggregation
from shared.semantic.kpi_formatter import (
    measure_format_has_units,
    measure_spreadsheet_override,
)
from src.api._sql_disclosure import (
    project_route_diagnostics,
    may_disclose_physical_sql,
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
from src.api.measure_values import coerce_measure_values, encode_dimension_values
from src.api.query_contracts import DeployedSnapshotConflict
from src.api.query_contracts import ComposedResultDimension, WireResultRows
# F-027-07: the plugin endpoint shares the per-tenant rate limiter with the
# headless API (previously it had none, despite being internet-facing
# through nginx). Both draw from the same per-tenant buckets.
from src.api.rate_limit import check_rate_limit
from src.api.governed_query import GovernedPreparationError, _prepare_governed_stages
from src.api.query_contracts import ExecuteRequest, _security_rule_ids
from src.api.query_failure_log import _log_preexec_failure
from src.api.query_observation import execute_with_observation
from src.api.result_column_roles import _execute_dimension_types
from src.ir.logical_query import (
    DeployedSnapshotUnavailableError,
    LogicalQuery,
    ModelNotDeployedError,
    SemanticBindingError,
    set_history_text,
)
from src.logging.query_logger import authenticated_query_actor
from src.routing.router import route_query
from src.security import Principal, RowSecurityCompileError
from src.security.persona_gate import (
    resolve_execution_persona,
)

router = APIRouter(route_class=QueryRoute, prefix="/api/v1/plugin", tags=["plugin"])

_MAX_LIMIT = 50_000


# ---------------------------------------------------------------------------
# Request / Response
# ---------------------------------------------------------------------------

# Canonical filter contract (F-027-03 / F-025-01): vocabulary, aliases
# and validation live in src.api.filter_contract — shared verbatim with
# the headless API so the two surfaces can never drift again.
PluginFilter = SemanticFilter
PluginMeasureFilter = SemanticMeasureFilter


class PluginOrderBy(StrictModel):
    field: str
    direction: str = "asc"


class PluginExecuteRequest(StrictModel):
    # F-027-01: strict — an unknown/misspelled field is a 422 naming the
    # field, never silently dropped (a dropped ``filters``/``dimensions``
    # typo would return an unfiltered grand total as the requested answer).
    project_id: str
    model_id: str
    expected_deployed_version_id: str | None = None
    measures: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    filters: list[PluginFilter] = Field(default_factory=list)
    measure_filters: list[PluginMeasureFilter] = Field(default_factory=list)
    limit: Optional[int] = Field(default=None, ge=1)
    # True only when ``limit`` is the user's intended top-N, rather than a
    # client/display extraction cap. Optional for backwards compatibility.
    limit_is_user_requested: bool = False
    offset: Optional[int] = Field(default=None, ge=0)
    order_by: list[PluginOrderBy] = Field(default_factory=list)
    persona_id: Optional[str] = None
    fact_group_id: Optional[str] = None
    model_fact_groups: Optional[dict[str, str]] = None
    model_personas: Optional[dict[str, str]] = None
    include_chart_members: bool = False


class PluginAnnotationField(BaseModel):
    title: str
    type: str
    format: Optional[str] = None


class PluginRouteTrace(BaseModel):
    """F-025-20: the route decision for a plugin query, surfaced so the Excel
    Query Trace modal can show whether the report hit an aggregate / pocket /
    source and the rewritten SQL — the same route-visibility the web pivot has.
    The rewritten SQL is the server's own (already persona-rewritten) query
    text; no raw client SQL is echoed.

    Bug-6389 [SECURITY]: ``rewritten_query`` carries the PHYSICAL schema/table/
    column names and the COMPILED row-security predicate, and was returned to
    any ``query``-capability caller — the same content the product already gates
    behind ``require_tenant_admin`` on ``/diagnostics/query-rewrites``. It is now
    withheld below the ``modeler`` tier (see ``_sql_disclosure``), with
    ``rewritten_query_redacted`` distinguishing a policy withhold from a route
    that simply produced no SQL."""

    route_type: str
    reason: str
    aggregate_id: Optional[str] = None
    pocket_id: Optional[str] = None
    rewritten_query: Optional[str] = None
    # True only when SQL existed and the caller's role was not entitled to it.
    rewritten_query_redacted: bool = False


class PluginChartFormats(BaseModel):
    """Presentation metadata for the measures in the accompanying extract."""

    measure_formats: dict[str, str | None]
    worksheet_formats: dict[str, str]
    currency_semantics: Literal["not_applicable"] = "not_applicable"


class PluginExecuteResponse(BaseModel):
    query: dict[str, Any]
    data: WireResultRows
    unsafe_whole_numbers: dict[int, list[str]] = Field(default_factory=dict)
    chart_members: ResultMembers | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    chart_formats: PluginChartFormats | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    annotation: Optional[dict[str, Any]] = None
    route: Optional[PluginRouteTrace] = None
    # Bug-7998 / F-027-02 [CRITICAL]: explicit completeness so the Report
    # Builder never inserts a capped extract as if it were the whole result.
    # ``row_limit`` is the effective cap applied to THIS request; ``has_more``
    # is True when more rows matched beyond the cap (fetch cap+1 + trim);
    # ``complete`` is its inverse.
    #
    # SCOPE (R6 finding 4): ``complete`` answers ONE question -- "did the row
    # cap withhold anything?" -- and answers it identically here and on
    # ``/api/v1/headless/query``. It is NOT a statement that the caller was
    # permitted to see everything: a row-security deny-all returns zero rows
    # with ``complete=True`` because the cap withheld nothing. That question is
    # answered by ``security_rules_applied`` below.
    row_limit: int = 0
    has_more: bool = False
    complete: bool = True
    result_meta: dict[str, Any]
    delivery: dict[str, Any]
    # Bug-8453 / R3 finding S-1: the row-security rule ids the router applied to
    # THIS execution (empty when none fired), carrying the ``__deny_all__``
    # sentinel when row security denied every row. Without it the Excel add-in
    # -- the product's headline BI surface -- could not tell "your policy grants
    # you no rows" from "this slice is empty", which is the whole point of
    # Bug-8453 and was still missing on this route. Rule IDS only, never
    # predicate SQL, so it discloses no data and no policy logic.
    security_rules_applied: list[str] = []
    # Phase 2: durable runtime evidence ID; retrieval remains scope-authorized.
    receipt_id: Optional[str] = None
    # Bug-10450: side-by-side totals are several governed answers, one receipt each.
    part_receipt_ids: Optional[list[str]] = None


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------

# Back-compat alias — the canonical implementation is
# filter_contract.build_logical_filters (F-027-03 / F-025-01).
_build_filters = build_logical_filters


def _compute_fingerprint(
    body: PluginExecuteRequest,
    filters: list[Any] | None = None,
    measure_filters: list[Any] | None = None,
) -> str:
    # F-027-17: shared semantic fingerprint (page-independent — same payload
    # the headless surface hashes, so the two cannot drift).
    fingerprint = semantic_fingerprint(
        model_id=body.model_id,
        measures=body.measures,
        dimensions=body.dimensions,
        filters=body.filters if filters is None else filters,
        measure_filters=body.measure_filters if measure_filters is None else measure_filters,
    )

    if body.fact_group_id is None and not body.model_fact_groups and not body.model_personas:
        return fingerprint
    import hashlib
    context = json.dumps({"fact_group_id": body.fact_group_id,
        "model_fact_groups": body.model_fact_groups, "model_personas": body.model_personas}, sort_keys=True)
    return hashlib.sha256(f"{fingerprint}:{context}".encode()).hexdigest()


def _build_annotation(
    measures: dict[str, Any],
    dimensions: list[Any],
    dimension_types: dict[str, str | None],
) -> dict[str, Any]:
    measures_ann: dict[str, dict[str, Any]] = {}
    for name, m in measures.items():
        measures_ann[name] = {
            "title": getattr(m, "display_name", None) or m.name,
            "type": default_aggregation(m),
            "format": getattr(m, "format", None),
        }
        if (token := measures_ann[name]["format"]) and (code := measure_spreadsheet_override(token)) is not None:
            measures_ann[name]["worksheet_format"] = code
        if getattr(m, "id", None) is not None:
            measures_ann[name]["id"] = str(m.id)
    dims_ann: dict[str, dict[str, Any]] = {}
    # Bug-8158: the annotation previously shipped ``timeDimensions: {}`` — a
    # literal empty map — so the Report Builder had no way to tell a time
    # dimension (date/period axis) from an ordinary categorical one. Populate
    # it from the resolved dimensions flagged ``is_time_dim``, mirroring the
    # dimensions/measures maps above. A time dimension appears in BOTH
    # ``dimensions`` (its axis role) and ``timeDimensions`` (its temporal role),
    # matching the Cube.js-style annotation shape the add-in consumes.
    time_dims_ann: dict[str, dict[str, Any]] = {}
    for d in dimensions:
        data_type = dimension_types.get(d.name)
        title = getattr(d, "display_name", None) or d.name
        identity = (
            {"identity": {"id": d.id, "grain_rank": d.grain_rank}}
            if isinstance(d, ComposedResultDimension) else {}
        )
        dims_ann[d.name] = {
            "title": title,
            # A dimension whose bind has no declared type defaults to text.
            "type": data_type or "string",
            **identity,
        }
        if getattr(d, "is_time_dim", False):
            time_dims_ann[d.name] = {
                "title": title,
                # Physical time dimensions report the real source type
                # (e.g. ``date``/``timestamp``); when the source type is
                # unavailable fall back to the generic ``time`` marker.
                "type": data_type or "time",
                **identity,
            }
    return {
        "measures": measures_ann,
        "dimensions": dims_ann,
        "timeDimensions": time_dims_ann,
    }


def _prepare_result_rows(
    body: PluginExecuteRequest, rows: list[dict[str, Any]], annotation: dict[str, Any],
    *, jsonb_values_decoded: bool = False,
) -> tuple[list[dict[str, Any]], ResultMembers | None, dict[int, list[str]]]:
    measures = annotation["measures"]
    dimensions = annotation["dimensions"]
    unsafe: dict[int, list[str]] = {}
    rows = coerce_measure_values(rows, measures, unsafe_whole_numbers=unsafe)
    members = None
    if body.include_chart_members:
        # Capture identity while a whole-number member is still distinct from literal text.
        members = wire_column_members(
            dimensions, rows, column_types={column: field["type"] for column, field in dimensions.items()},
            jsonb_values_decoded=jsonb_values_decoded,
        )
    return encode_dimension_values(rows, dimensions.keys() - measures.keys()), members, unsafe


def _chart_formats(
    columns: list[str],
    dimensions: dict[str, Any],
    measure_formats: dict[str, str | None],
) -> PluginChartFormats | None:
    # An explicit null format means unformatted. A missing column means the
    # execution did not prove the format for that column.
    if dimensions.keys() & measure_formats.keys():
        return None
    if len(columns) != len(set(columns)) or set(columns) != dimensions.keys() | measure_formats.keys():
        return None
    # Binding proves the format, but replay has no evidence that a currency
    # symbol or arbitrary literal unit names the units of the returned rows.
    if any(token and measure_format_has_units(token) for token in measure_formats.values()):
        return None
    return PluginChartFormats(
        measure_formats=measure_formats,
        worksheet_formats={
            column: code for column, token in measure_formats.items()
            if token and (code := measure_spreadsheet_override(token)) is not None
        },
    )


def _query_echo(
    body: PluginExecuteRequest, effective_limit: int, persona_id: str | None,
    deployed_version_id: object, executed_fact_group_id: str | None, filters: list,
) -> dict[str, Any]:
    return {
        "measures": body.measures,
        "dimensions": body.dimensions,
        "measure_filters": [f.model_dump(mode="json") for f in body.measure_filters],
        "limit": effective_limit,
        "offset": body.offset or 0,
        "filters": [f.model_dump(mode="json") for f in body.filters],
        # Preserve the replay echo. Drill uses canonical operators and cannot
        # express the ESCAPE clause required by literal substring filters.
        "drill_filters": None if any(f.like_escape for f in filters) else [
            {"dimension": f.dimension_name, "operator": f.operator, "value": f.value}
            for f in filters
        ],
        "order_by": [o.model_dump(mode="json") for o in body.order_by],
        "persona_id": persona_id,
        "deployed_version_id": str(deployed_version_id) if deployed_version_id else None,
        "fact_group_id": executed_fact_group_id or body.fact_group_id,
    }


def _check_list_version(body: PluginExecuteRequest, version: Any) -> None:
    if body.expected_deployed_version_id is not None and (
        version is None or str(version) != body.expected_deployed_version_id
    ):
        raise HTTPException(status_code=409, detail=NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL)


async def _composed_response(
    db: AsyncSession,
    body: PluginExecuteRequest,
    logical_query: LogicalQuery,
    model: Any,
    current_user: CurrentUser,
    *,
    filters: list,
    order_by: list,
    effective_limit: int,
) -> PluginExecuteResponse | None:
    """Lane 4: composite measures and separate-group measures take the composed path."""
    from src.api.composed_delegation import composed_result_measures, execute_composed, needs_composition
    from src.semantic.snapshot_resolver import resolve_deployed_shape

    if body.measure_filters or not await needs_composition(db, body.model_id, logical_query):
        return None
    shape = await resolve_deployed_shape(model, db)
    answer, persona_id = await execute_composed(
        db, model=model, shape=shape,
        persona_id=body.persona_id, measures=body.measures, dimensions=body.dimensions,
        fact_group_id=body.fact_group_id, model_fact_groups=body.model_fact_groups,
        model_personas=body.model_personas,
        filters=filters, order_by=order_by, limit=effective_limit + 1, offset=body.offset,
        current_user=current_user, client_kind="plugin",
    )
    if body.expected_deployed_version_id is not None:
        _check_list_version(body, answer.executed_deployed_version_id)
    measures = composed_result_measures(shape, answer.columns, body.measures)
    # T20-DEEP-AUDIT F04: the probe row tells a capped result from a complete one,
    # reported exactly as the ordinary path does (a user's own TOP N is complete).
    has_more = len(answer.rows) > effective_limit
    user_limit_is_binding = bool(
        body.limit_is_user_requested and body.limit is not None and body.limit <= _MAX_LIMIT
    )
    partial = bool(has_more and not user_limit_is_binding)
    annotation = _build_annotation(measures, answer._composed_dimensions, answer.column_types)
    rows, chart_members, unsafe = _prepare_result_rows(
        body, answer.rows[:effective_limit], annotation, jsonb_values_decoded=answer._jsonb_values_decoded,
    )
    chart_formats = None
    if (body.include_chart_members and answer.output_measures is not None
            and answer.executed_deployed_version_id and answer.executed_deploy_epoch is not None):
        chart_formats = _chart_formats(
            answer.columns, annotation["dimensions"],
            {column: measure.format for column, measure in answer.output_measures.items()},
        )
    may_disclose = await may_disclose_physical_sql(
        db, current_user, project_id=body.project_id, model_id=body.model_id,
    )
    return PluginExecuteResponse(
        query=_query_echo(
            body, effective_limit, persona_id, answer.executed_deployed_version_id, answer.executed_fact_group_id, filters,
        ),
        data=rows,
        unsafe_whole_numbers=unsafe,
        chart_members=chart_members,
        chart_formats=chart_formats,
        annotation=annotation,
        row_limit=effective_limit,
        has_more=has_more,
        complete=not has_more,
        result_meta={
            "version": 1, "result_id": str(uuid4()),
            "completeness": "partial" if partial else "complete",
            "overflow": partial, "reasons": ["query_row_limit"] if partial else [],
            "rows_returned": len(rows), "effective_row_limit": effective_limit,
            "limit_source": "user_requested" if user_limit_is_binding else "excel_query_max",
            "user_requested_limit": body.limit if body.limit_is_user_requested else None,
            "total_rows": None if partial else len(rows),
            "total_rows_lower_bound": len(rows) + 1 if partial else len(rows),
        },
        delivery={"rows_in_payload": len(rows), "is_preview": False, "more_pages": False},
        security_rules_applied=answer.security_rules_applied,
        route=PluginRouteTrace(
            route_type=answer.route_type,
            **project_route_diagnostics(
                answer, answer.security_rules_applied, entitled=may_disclose,
                period_cells_route=answer._period_cells_route,
            ),
        ),
        receipt_id=answer.receipt_id,
        part_receipt_ids=answer.part_receipt_ids,
    )


@router.post("/execute", response_model=PluginExecuteResponse)
async def plugin_execute(
    body: PluginExecuteRequest,
    response: Response,
    current_user: CurrentUser = Depends(require_capability("query")),
) -> PluginExecuteResponse:
    # Bug-6381: validate ids at the boundary so a malformed (non-UUID)
    # project_id/model_id returns a clean 400 rather than a 500 from the
    # downstream UUID parse in shared.auth.project_access.
    validate_uuid_id(body.model_id, field_name="model_id")
    validate_uuid_id(body.project_id, field_name="project_id")
    enforce_model_scope(current_user, body.model_id)
    remaining = await check_rate_limit(current_user)
    response.headers["X-RateLimit-Remaining"] = str(remaining)

    if not body.measures:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="At least one measure is required.",
        )

    filters = _build_filters(body.filters)
    measure_filters = build_logical_measure_filters(body.measure_filters)
    # F-027-17: shared order-by direction validation (invalid -> 422).
    order_by = paging_order(normalize_order_by(body.order_by), body.dimensions, body.offset)
    fingerprint = _compute_fingerprint(body, filters=filters, measure_filters=measure_filters)

    effective_limit = min(body.limit, _MAX_LIMIT) if body.limit else _MAX_LIMIT
    effective_offset = body.offset or 0
    # Bug-7998 / F-027-02: fetch one extra row to detect truncation by the
    # cap; the probe row is trimmed before returning (see below).
    probe_limit = effective_limit + 1

    logical_query = LogicalQuery(
        model_id=body.model_id,
        protocol="plugin",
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
        offset=effective_offset,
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
            _check_list_version(body, getattr(authorized_model, "deployed_version_id", None))
            composed = await _composed_response(
                db, body, logical_query, authorized_model, current_user,
                filters=filters, order_by=order_by, effective_limit=effective_limit,
            )
            if composed is not None:
                return composed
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
                    _check_list_version(body, getattr(bound.model, "deployed_version_id", None))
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
                        requested_fact_group_id=ExecuteRequest(
                            model_id=body.model_id, raw_query="", fact_group_id=body.fact_group_id,
                            model_fact_groups=body.model_fact_groups,
                        ).requested_group_for(body.model_id),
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
                                    e, surface="/api/v1/plugin/execute",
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
                    # Bug-8809: identifier-free body; specifics go to the log.
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=row_security_misconfigured_detail(
                            e, surface="/api/v1/plugin/execute",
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

                # F-030-01: shared observed pipeline — filter/result security
                # audits, execution with source fallback, QueryLog + miss log +
                # metrics + audit record. Identical machinery to /execute.
                try:
                    rows, _bytes_processed, columns, _source, _elapsed_ms, decision = (
                        await execute_with_observation(
                            bound=bound,
                            decision=decision,
                            db=db,
                            user_identity=current_user.email,
                            tenant_id=current_user.tenant_id,
                            persona=persona,
                            # F-025-12: tag every plugin-execute QueryLog/QueryMissLog row
                            # with client_kind="plugin" so Excel workload is attributable
                            # in telemetry, audit and ROI scoring (the shared observed
                            # pipeline already writes the rows; without this they were
                            # attributed to a null client).
                            client_kind="plugin",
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
                        "plugin",
                        _exc,
                        _preexec_start,
                        persona_id=persona.id if persona is not None else None,
                        client_kind="plugin",
                    )
                raise

            # Bug-7998 / F-027-02: trim the probe row and report completeness.
            has_more = len(rows) > effective_limit
            if has_more:
                rows = rows[:effective_limit]

            measures = {m.name: m for m in bound.resolved_measures}

            may_disclose = await may_disclose_physical_sql(
                db, current_user, project_id=body.project_id, model_id=body.model_id,
            )
            rule_ids = _security_rule_ids(decision)

            annotation = _build_annotation(
                measures,
                bound.resolved_dimensions,
                await _execute_dimension_types(bound, columns, db),
            )
            rows, chart_members, unsafe = _prepare_result_rows(body, rows, annotation)
            chart_formats = None
            if body.include_chart_members and bound.deployed_shape is not None:
                chart_formats = _chart_formats(
                    columns, annotation["dimensions"],
                    {column: field["format"] for column, field in annotation["measures"].items()},
                )

            user_limit_is_binding = bool(
                body.limit_is_user_requested
                and body.limit is not None
                and body.limit <= _MAX_LIMIT
            )
            semantic_partial = bool(has_more and not user_limit_is_binding)
            result_meta = {
                "version": 1,
                "result_id": str(uuid4()),
                "completeness": "partial" if semantic_partial else "complete",
                "overflow": semantic_partial,
                "reasons": ["query_row_limit"] if semantic_partial else [],
                "rows_returned": len(rows),
                "effective_row_limit": effective_limit,
                "limit_source": (
                    "user_requested"
                    if user_limit_is_binding
                    else "excel_query_max"
                ),
                "user_requested_limit": body.limit if body.limit_is_user_requested else None,
                "total_rows": None if semantic_partial else len(rows),
                "total_rows_lower_bound": len(rows) + 1 if semantic_partial else len(rows),
            }

            return PluginExecuteResponse(
                query=_query_echo(
                    body, effective_limit, str(persona.id) if persona is not None else None,
                    getattr(bound.model, "deployed_version_id", None),
                    bound.logical_query.composed_fact_group_id, filters,
                ),
                data=rows,
                unsafe_whole_numbers=unsafe,
                chart_members=chart_members,
                chart_formats=chart_formats,
                annotation=annotation,
                row_limit=effective_limit,
                has_more=has_more,
                complete=not has_more,
                result_meta=result_meta,
                delivery={
                    "rows_in_payload": len(rows),
                    "is_preview": False,
                    "more_pages": False,
                },
                security_rules_applied=rule_ids,
                # F-025-20: route trace from the (possibly fallback-re-routed)
                # decision returned by execute_with_observation. Coerce to str so a
                # non-string field can never 500 the response (the route trace is
                # informational, never load-bearing).
                route=PluginRouteTrace(
                    route_type=str(decision.route_type),
                    **project_route_diagnostics(decision, rule_ids, entitled=may_disclose),
                    rewritten_query=(
                        str(decision.rewritten_query)
                        if may_disclose and decision.rewritten_query is not None else None
                    ),
                    rewritten_query_redacted=not may_disclose and decision.rewritten_query is not None,
                ),
                receipt_id=decision.receipt_id,
            )
