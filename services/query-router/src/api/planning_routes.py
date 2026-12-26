"""HTTP explain and validate routes for governed queries."""
from __future__ import annotations

import dataclasses

from fastapi import APIRouter, Depends, HTTPException, Header, Request, status

import shared.auth.middleware as auth_middleware
import shared.auth.project_access as _owner_auth_project_access
import shared.db.session as _owner_db_session
import src.api.named_object_routes as named_object_routes
import src.api.query_admission as query_admission
import src.api.query_contracts as _owner_api_query_contracts
import src.api.query_explain as query_explain
import src.api.query_failure_log as _owner_api_query_failure_log
import src.api.query_validate as query_validate
import src.security as _owner_src_security
import src.security.persona_gate as security_persona_gate
from shared.audit.impersonation import record_impersonation
from shared.auth.middleware import (
    CurrentUser,
    require_capability_or_service_scope,
    require_capability_or_service_scopes,
)
from shared.auth.service_principal import SCOPE_KPI_QUERY_EXECUTE, SCOPE_POCKET_REFRESH
from shared.semantic.named_set_deadline import (
    NAMED_SET_DEADLINE_HEADER,
    deadline_timeout,
    received_deadline,
)
from src.api._simulate import (
    persona_current_user_for_principal,
    resolve_principal,
    simulate_headers_present,
)
from src.api._sql_disclosure import disclose_explain_response
from src.api.named_list_binding import (
    named_list_lookup_budget,
    named_list_request_budget,
    reserve_named_list_proofs,
)
from src.api.field_compatibility import request_preparation_memo
from src.api.pocket_refresh_identity import pocket_refresh_subject
from src.api.query_contracts import (
    BatchExplainRequest,
    BatchExplainResponse,
    ExecuteRequest,
    ExplainResponse,
    ValidateResponse,
)
from src.api.query_parameters import (
    _route_for_grouping_sets,
    _validate_force_route,
    _validate_grouping_sets,
)
from src.api.query_route import QueryRoute
from src.api.rate_limit import check_rate_limit

router = APIRouter(route_class=QueryRoute)


@router.post(
    "/explain/batch", response_model=BatchExplainResponse, response_model_exclude_none=True,
    dependencies=[Depends(named_list_request_budget)],
)
async def explain_batch(
    body: BatchExplainRequest,
    current_user: CurrentUser = Depends(
        require_capability_or_service_scopes(
            "query", (SCOPE_KPI_QUERY_EXECUTE, SCOPE_POCKET_REFRESH),
        )
    ),
    request: Request = None,
) -> BatchExplainResponse:
    """Bind independent statements under one resolved model and persona."""
    deadline = received_deadline(request.headers.get(NAMED_SET_DEADLINE_HEADER)) if request else None
    if body.include_join_key_fields and body.expected_deployed_version_id is None:
        raise HTTPException(status_code=422, detail="Join-key projection metadata needs a deployed version")
    kpi_snapshot_call = query_admission._require_kpi_query_context(current_user, request, body.client_kind, body.model_id)
    auth_middleware.enforce_model_scope(current_user, body.model_id)
    principal = _owner_src_security.Principal.from_current_user(current_user)
    if kpi_snapshot_call:
        principal = dataclasses.replace(principal, unmatched_role_coverage_exempt=True)
    async for db in _owner_db_session.get_tenant_db(current_user.tenant_id):
        model = await _owner_auth_project_access.load_authorized_model(
            db, current_user, model_id=body.model_id, min_role="viewer",
            service_scope_verified=True,
        )
        if body.expected_deployed_version_id is not None and (
            model.deployed_version_id is None
            or str(model.deployed_version_id) != body.expected_deployed_version_id
        ):
            raise HTTPException(
                status_code=409,
                detail="Deployed model changed; reload its field surface",
            )
        if body.saved_item and model.deployed_version_id is None:
            raise HTTPException(status_code=409, detail="Model is not deployed")
        persona = await security_persona_gate.resolve_execution_persona(
            db, current_user=current_user, model_id=body.model_id,
            requested_persona_id=body.persona_id,
        )
        verdicts = []
        join_key_fields = [] if body.include_join_key_fields else None
        start_statement_budget = reserve_named_list_proofs(len(body.statements))
        # Every statement is judged over the same deployed version: read its
        # field-compatibility metadata once. Persona and security state are
        # still read for each statement.
        preparation_memo: dict = {}
        request_preparation_memo.set(preparation_memo)
        for statement in body.statements:
            statement_request = _owner_api_query_contracts.ExecuteRequest(
                model_id=body.model_id, persona_id=body.persona_id,
                raw_query=statement, protocol="jdbc",
                client_kind="kpi" if kpi_snapshot_call else None,
                fact_group_id=body.fact_group_id, model_fact_groups=body.model_fact_groups,
                model_personas=body.model_personas,
            )
            try:
                with named_list_lookup_budget(start_statement_budget()):
                    async with deadline_timeout(deadline):
                        plan = await query_explain._handle_explain(
                            statement_request, db, principal=principal,
                            persona_id=str(persona.id) if persona else None,
                            persona=persona, current_user=current_user,
                            measure_filters=body.measure_filters,
                            join_key_deployed_version_id=(
                                body.expected_deployed_version_id if body.include_join_key_fields else None
                            ),
                            **({"saved_item_model_slug": model.slug} if body.saved_item else {}),
                        )
            except Exception as exc:
                if isinstance(exc, TimeoutError):
                    # A read cut off by the deadline must not answer a later statement.
                    preparation_memo.clear()
                if isinstance(exc, TimeoutError) and body.require_verdicts:
                    raise HTTPException(
                        status_code=503, detail=named_object_routes._DEPLOY_AUTHORITY_CATALOGUE_UNAVAILABLE_DETAIL,
                    ) from exc
                if body.require_verdicts and not (
                    isinstance(exc, HTTPException)
                    and named_object_routes._is_query_bind_refusal(exc)
                ):
                    raise
                if not isinstance(exc, HTTPException):
                    _owner_api_query_failure_log.logger.warning(
                        "Batch explain statement failed unexpectedly; withheld", exc_info=True,
                    )
                # Each failed statement is withheld; the remaining statements
                # still receive independent verdicts from the same binder path.
                verdicts.append(False)
                if join_key_fields is not None:
                    join_key_fields.append(None)
            else:
                verdicts.append(True)
                if join_key_fields is not None:
                    join_key_fields.append(plan._join_key_field)
        return BatchExplainResponse(
            verdicts=verdicts, join_key_fields=join_key_fields, saved_item=True if body.saved_item else None,
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post("/explain", response_model=ExplainResponse, dependencies=[Depends(named_list_request_budget)])
async def explain_query(
    body: ExecuteRequest,
    current_user: CurrentUser = Depends(
        require_capability_or_service_scopes(
            "query", (SCOPE_KPI_QUERY_EXECUTE, SCOPE_POCKET_REFRESH),
        )
    ),
    x_simulate_principal: str | None = Header(default=None, alias="X-Tessallite-Simulate-Principal"),
    x_simulate_roles: str | None = Header(default=None, alias="X-Tessallite-Simulate-Roles"),
    x_simulate_groups: str | None = Header(default=None, alias="X-Tessallite-Simulate-Groups"),
    x_simulate_claims: str | None = Header(default=None, alias="X-Tessallite-Simulate-Claims"),
    request: Request = None,
) -> ExplainResponse:
    await check_rate_limit(current_user)
    kpi_snapshot_call = query_admission._require_kpi_query_context(current_user, request, body.client_kind, body.model_id)
    auth_middleware.enforce_model_scope(current_user, body.model_id)
    _validate_force_route(body.force_route)
    _validate_grouping_sets(body.grouping_sets, body.force_route)
    body = _route_for_grouping_sets(body)
    principal = resolve_principal(
        current_user, x_simulate_principal, x_simulate_roles,
        x_simulate_groups, x_simulate_claims,
    )
    if kpi_snapshot_call:
        principal = dataclasses.replace(principal, unmatched_role_coverage_exempt=True)
    _simulated = simulate_headers_present(
        x_simulate_principal, x_simulate_roles, x_simulate_groups, x_simulate_claims,
    )
    async for db in _owner_db_session.get_tenant_db(current_user.tenant_id):
        model = await _owner_auth_project_access.load_authorized_model(
            db, current_user, model_id=body.model_id, min_role="viewer",
            service_scope_verified=True,  # Bug-8613: scope verified by require_capability_or_service_scope
        )
        refresh_subject = await pocket_refresh_subject(db, current_user, body.model_id)
        if refresh_subject is not None:
            refresh_user, effective_persona = refresh_subject
            principal = _owner_src_security.Principal.from_current_user(refresh_user)
            persona_current_user = current_user
        else:
            # Resolve the same simulated persona and RLS principal as execute.
            persona_current_user = persona_current_user_for_principal(
                current_user, principal, simulated=_simulated,
            )
            effective_persona = await security_persona_gate.resolve_execution_persona(
                db, current_user=persona_current_user, model_id=body.model_id,
                requested_persona_id=body.persona_id,
            )
        if _simulated:
            await record_impersonation(
                db, actor=current_user, model_id=model.id, project_id=model.project_id,
                principal=principal, persona_id=effective_persona.id if effective_persona else None,
                operation="explain",
            )
        result = await query_explain._handle_explain(
            body, db, principal=principal,
            persona_id=str(effective_persona.id) if effective_persona else None,
            persona=effective_persona, current_user=persona_current_user,
        )
        return await disclose_explain_response(
            result, db, current_user, model=model, force_route=body.force_route,
        )


@router.post("/validate", response_model=ValidateResponse, dependencies=[Depends(named_list_request_budget)])
async def validate_query(
    body: ExecuteRequest,
    current_user: CurrentUser = Depends(
        require_capability_or_service_scope("query", SCOPE_POCKET_REFRESH)
    ),
) -> ValidateResponse:
    """Parse + bind without routing or executing.

    Definition-level refusals are returned in the response body. Operational
    failures for pocket refresh callers use an HTTP error.
    """
    await check_rate_limit(current_user)
    auth_middleware.enforce_model_scope(current_user, body.model_id)
    async for db in _owner_db_session.get_tenant_db(current_user.tenant_id):
        await _owner_auth_project_access.load_authorized_model(
            db, current_user, model_id=body.model_id, min_role="viewer",
            service_scope_verified=True,  # Bug-8613: scope verified by require_capability_or_service_scope
        )
        try:
            refresh_subject = await pocket_refresh_subject(db, current_user, body.model_id)
        except HTTPException as exc:
            # A 403 from creator resolution is a confirmed identity refusal.
            # Authentication and model-scope checks have already run above.
            if exc.status_code != status.HTTP_403_FORBIDDEN:
                raise
            return query_validate._persona_refusal_validate_response(exc, [])
        if refresh_subject is not None:
            effective_user, effective_persona = refresh_subject
            return await query_validate._handle_validate(
                body, db,
                principal=_owner_src_security.Principal.from_current_user(effective_user),
                persona_id=str(effective_persona.id) if effective_persona else None,
                persona=effective_persona, current_user=current_user,
            )
        effective_persona = await security_persona_gate.resolve_execution_persona(
            db,
            current_user=current_user,
            model_id=body.model_id,
            requested_persona_id=body.persona_id,
        )
        return await query_validate._handle_validate(
            body, db,
            principal=_owner_src_security.Principal.from_current_user(current_user),
            persona_id=str(effective_persona.id) if effective_persona else None,
            persona=effective_persona,
            current_user=current_user,
        )
