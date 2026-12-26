"""HTTP query execution and disclosure of governed answers."""
from __future__ import annotations

import dataclasses
import logging
import time
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Header, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

import shared.auth.middleware as auth_middleware
import shared.auth.project_access as _owner_auth_project_access
import shared.db.session as _owner_db_session
import shared.middleware.internal_bypass as middleware_internal_bypass
import src.api.governed_query as governed_query
import src.api.query_admission as query_admission
import src.api.query_execution as query_execution
import src.api.query_failure_log as _owner_api_query_failure_log
import src.logging.query_logger as _owner_logging_query_logger
import src.security as _owner_src_security
import src.security.persona_gate as security_persona_gate
from shared.audit.impersonation import record_impersonation
from shared.auth.middleware import (
    CurrentServiceUser,
    CurrentUser,
    is_human_tenant_admin_or_system_admin,
    require_capability_or_service_scopes,
)
from shared.auth.service_principal import (
    SCOPE_DATA_QUALITY,
    SCOPE_KPI_QUERY_EXECUTE,
    SCOPE_POCKET_REFRESH,
)
from shared.middleware.internal_bypass import INTERNAL_BYPASS_HEADER
from shared.schemas.domains.dimensions_measures import OutputMeasureFormat, measure_format_presentation
from src.api._simulate import (
    persona_current_user_for_principal,
    resolve_principal,
    simulate_headers_present,
)
from src.api._sql_disclosure import disclose_execute_response
from src.api.named_list_binding import named_list_request_budget
from src.api.pocket_refresh_identity import pocket_refresh_subject
from src.api.query_contracts import ExecuteRequest, ExecuteResponse
from src.api.query_parameters import (
    _route_for_grouping_sets,
    _validate_force_route,
    _validate_grouping_sets,
)
from src.api.query_route import QueryRoute
from src.api.rate_limit import check_rate_limit

router = APIRouter(route_class=QueryRoute)
_logger = logging.getLogger("src.api.routes")


@router.post("/execute", response_model=ExecuteResponse, dependencies=[Depends(named_list_request_budget)])
async def execute_query(
    body: ExecuteRequest,
    request: Request,
    current_user: CurrentUser = Depends(
        # KPI evaluation and data-quality checks use dedicated scopes
        # without receiving the broader pocket-refresh capability.
        # KPI bind probes use the same narrow authority below.
        require_capability_or_service_scopes(
            "query", (SCOPE_KPI_QUERY_EXECUTE, SCOPE_POCKET_REFRESH, SCOPE_DATA_QUALITY),
        )
    ),
    x_simulate_principal: str | None = Header(default=None, alias="X-Tessallite-Simulate-Principal"),
    x_simulate_roles: str | None = Header(default=None, alias="X-Tessallite-Simulate-Roles"),
    x_simulate_groups: str | None = Header(default=None, alias="X-Tessallite-Simulate-Groups"),
    x_simulate_claims: str | None = Header(default=None, alias="X-Tessallite-Simulate-Claims"),
    project_id: Annotated[uuid.UUID | None, Query()] = None,
) -> ExecuteResponse:
    await check_rate_limit(current_user, gateway_request=request)
    # KPI snapshot evaluation is the only caller of the dedicated KPI query
    # scope. Require both the declared client origin and the rotating platform
    # HMAC marker so a leaked scoped token cannot turn this generic endpoint
    # into an arbitrary data-read primitive. The marker is added by
    # model-service's internal KPI evaluator and is not user-controlled.
    _kpi_snapshot_call = query_admission._require_kpi_query_context(current_user, request, body.client_kind, body.model_id)
    # Agent, KPI and named-set consumers use the pinned IDs for live AI tag checks.
    internal = middleware_internal_bypass.is_internal_request_header(
        request.headers.get(INTERNAL_BYPASS_HEADER) if request is not None else None,
    )
    if body.client_kind == "plugin" and not internal:
        raise HTTPException(status_code=403, detail="Plugin attribution requires internal service context")
    internal_lineage = internal and body.client_kind in {"agent", "kpi", "maintenance"}
    named_query_aliases = None
    trusted_jdbc_gateway = False
    if body.protocol == "jdbc" and request is not None and (
        body.relation_aliases or body.jdbc_relation_scopes is not None
    ):
        internal_header = request.headers.get(INTERNAL_BYPASS_HEADER, "")
        trusted_jdbc_gateway = (
            internal_header.isascii() and middleware_internal_bypass.is_internal_request_header(internal_header)
        )
        if trusted_jdbc_gateway and body.relation_aliases:
            named_query_aliases = body.relation_aliases
    _data_quality_call = (
        isinstance(current_user, CurrentServiceUser)
        and SCOPE_DATA_QUALITY in current_user.service_scopes
    )
    if _data_quality_call and (
        body.client_kind != "maintenance"
        or not middleware_internal_bypass.is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER))
    ):
        raise HTTPException(status_code=403, detail="Data-quality execution requires internal service context")
    auth_middleware.enforce_model_scope(current_user, body.model_id)
    if body.jdbc_relation_scopes is not None:
        governed_query.validate_jdbc_relation_scopes(body, trusted_gateway=trusted_jdbc_gateway)
    _validate_force_route(body.force_route)
    _validate_grouping_sets(body.grouping_sets, body.force_route)
    body = _route_for_grouping_sets(body)
    principal = resolve_principal(
        current_user, x_simulate_principal, x_simulate_roles,
        x_simulate_groups, x_simulate_claims,
    )
    if _kpi_snapshot_call:
        # This flag exempts only the unmatched-role coverage denial. It does
        # not skip wildcard/explicit RLS rules, and it is reachable only after
        # the typed scope + rotating internal marker checks above.
        principal = dataclasses.replace(
            principal, unmatched_role_coverage_exempt=True,
        )
    _simulated = simulate_headers_present(
        x_simulate_principal, x_simulate_roles, x_simulate_groups, x_simulate_claims,
    )
    with _owner_logging_query_logger.authenticated_query_actor(
        current_user.email or current_user.user_id,
        account_id=current_user.account_id,
        display_identity=getattr(current_user, "display_identity", None),
    ):
        async for db in _owner_db_session.get_tenant_db(current_user.tenant_id):
            model = await _owner_auth_project_access.load_authorized_model(
                db, current_user, model_id=body.model_id, project_id=project_id, min_role="viewer",
                service_scope_verified=True,  # Bug-8613: scope verified by the route dependency
            )
            refresh_subject = await pocket_refresh_subject(db, current_user, body.model_id)
            if refresh_subject is not None:
                # The pocket row-count probe executes through this route. Bind it
                # to the same live creator and persona as refresh explain/validate.
                persona_current_user, effective_persona = refresh_subject
                principal = _owner_src_security.Principal.from_current_user(persona_current_user)
            else:
                # Bug-8301: resolve the effective persona against the SIMULATED
                # identity, matching its RLS principal and default filters.
                persona_current_user = persona_current_user_for_principal(
                    current_user, principal, simulated=_simulated,
                )
                effective_persona = await security_persona_gate.resolve_execution_persona(
                    db,
                    current_user=persona_current_user,
                    model_id=body.model_id,
                    requested_persona_id=body.persona_id,
                )
            if _simulated:
                await record_impersonation(
                    db, actor=current_user, model_id=model.id, project_id=model.project_id,
                    principal=principal, persona_id=effective_persona.id if effective_persona else None,
                    operation="execute",
                )
            # Bug-7674: persist a QueryLog error row for pre-execution failures
            # (parse / bind / persona-gate / route-typed-rejection) that raise
            # before a BoundQuery exists. Execution-boundary failures self-mark
            # (already logged) and are skipped here to avoid a double row.
            _preexec_start = time.monotonic()
            try:
                from src.execution.dispatcher import member_timestamp_identity, source_execution_purpose
                from shared.source_executor import USER_QUERY_PURPOSE

                with (
                    source_execution_purpose(SCOPE_DATA_QUALITY if _data_quality_call else USER_QUERY_PURPOSE),
                    member_timestamp_identity(
                        body.caption_dimensions is not None or body.client_kind == "hierarchy_preview",
                    ),
                ):
                    result = await query_execution._handle_execute(
                        body,
                        db,
                        user_identity=principal.user_identity,
                        principal=principal,
                        current_user=persona_current_user,
                        service_scope_verified=True,
                        persona_id=str(effective_persona.id) if effective_persona else None,
                        persona=effective_persona,
                        tenant_id=current_user.tenant_id,
                        **({"named_query_aliases": named_query_aliases} if named_query_aliases else {}),
                    )
                    if body.protocol == "mcp":
                        result = await _mcp_disclosure_result(result, db)
                    elif body.client_kind == "agent":
                        from shared.result_members import wire_column_members
                        from src.api.measure_values import decimal_result_columns

                        presentation_metadata: dict[str, Any] = {
                            "decimal_columns": decimal_result_columns(result.rows, result.columns),
                        }
                        if internal_lineage:
                            presentation_metadata["executed_persona"] = {
                                "persona_id": str(effective_persona.id) if effective_persona else None,
                            }
                            # Unresolved outputs can still have a declared role in the
                            # agent's structured projection. Identity does not assign a role.
                            presentation_metadata["result_members"] = wire_column_members(
                                (column for column in result.columns
                                 if result.column_roles.get(column) != "measure"),
                                result.rows,
                                column_types=result.column_types,
                                jsonb_values_decoded=result._jsonb_values_decoded,
                            )
                        result = result.model_copy(update=presentation_metadata)
                    if result.output_measures is not None and not (
                        body.client_kind == "agent" and internal_lineage
                    ):
                        # The SQL panel needs the bound format, never the underlying
                        # measure's name or id. Leave the cached answer intact.
                        public: dict[str, Any] = {"output_measures": None}
                        if body.protocol == "jdbc" and body.client_kind is None:
                            public["measure_formats"] = {
                                column: OutputMeasureFormat(
                                    format=measure.format,
                                    format_presentation=measure_format_presentation(measure.format),
                                )
                                for column, measure in result.output_measures.items()
                                if measure.format
                            } or None
                        result = result.model_copy(update=public)
                    if internal_lineage and body.client_kind == "maintenance" and (
                        is_human_tenant_admin_or_system_admin(current_user)
                    ):
                        result = result.model_copy(update={
                            "row_security_simulation": result._row_security_binding,
                        })
                    return await disclose_execute_response(
                        result, db, current_user, model=model, force_route=body.force_route,
                        internal_lineage=internal_lineage,
                        internal_kpi=internal_lineage and body.client_kind == "kpi",
                        mcp=body.protocol == "mcp",
                    )
            except HTTPException as _exc:
                if not getattr(_exc, "_tessallite_failure_logged", False):
                    await _owner_api_query_failure_log._log_preexec_failure(
                        db,
                        principal.user_identity,
                        current_user.tenant_id,
                        body.raw_query,
                        body.protocol,
                        _exc,
                        _preexec_start,
                        persona_id=effective_persona.id if effective_persona else None,
                        client_kind=body.client_kind,
                    )
                raise


async def _mcp_disclosure_result(result: ExecuteResponse, db: AsyncSession) -> ExecuteResponse:
    """Release MCP values only after the shared live lineage/tag authority agrees."""
    from shared.semantic.ai_disclosure import result_values_may_reach_ai

    # _handle_execute may have stored this response in the shared result cache.
    # A withheld MCP response must not erase that cached owner's rows.
    result = result.model_copy(deep=True)
    try:
        allowed = await result_values_may_reach_ai(db, result.bound_source_columns)
    except Exception:
        _logger.exception("Could not prove MCP result disclosure")
        allowed = False
    result.ai_disclosure = "allowed" if allowed else "withheld"
    if not allowed:
        result.rows = []
    return result
