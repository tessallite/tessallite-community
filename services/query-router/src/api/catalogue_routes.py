"""HTTP field-surface and member discovery routes."""
from __future__ import annotations

import time
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Header, Query, Request
from sqlalchemy import select

import shared.auth.middleware as auth_middleware
import shared.auth.project_access as _owner_auth_project_access
import shared.db.session as _owner_db_session
import src.api.discover_members as api_discover_members
import src.api.field_surface as _owner_api_field_surface
import src.api.query_contracts as _owner_api_query_contracts
import src.api.query_failure_log as _owner_api_query_failure_log
import src.api.shared_member_execute as _owner_api_shared_member_execute
import src.logging.query_logger as _owner_logging_query_logger
import src.security.persona_gate as security_persona_gate
from shared.audit.impersonation import record_impersonation
from shared.auth.middleware import (
    CurrentEmbedUser,
    CurrentServiceUser,
    CurrentUser,
    require_capability,
    require_capability_or_service_scope,
    require_service_scope,
)
from shared.auth.project_access import load_authorized_model
from shared.auth.service_principal import SCOPE_POCKET_REFRESH, SCOPE_PUBLIC_GLOSSARY_SURFACE
from shared.db.models import Persona
from shared.security.persona_resolver import widens_visibility
from src.api._simulate import (
    persona_current_user_for_principal,
    resolve_principal,
    simulate_headers_present,
)
from src.api._sql_disclosure import may_disclose_physical_sql
from src.api.field_surface import _parse_model_personas
from src.api.query_contracts import DiscoverMembersRequest, DiscoverMembersResponse, FieldSurface
from src.api.query_route import QueryRoute
from src.api.rate_limit import check_rate_limit

router = APIRouter(route_class=QueryRoute)


@router.get("/models/{model_id}/field-surface", response_model=_owner_api_query_contracts.CatalogueFieldSurface)
async def model_field_surface(
    model_id: str,
    persona_id: str | None = None,
    # Bug-10452: "<model_id>:<persona_id>" per foreign model, so composite
    # discovery probes operands under the same choices execution will use.
    model_persona: Annotated[list[str] | None, Query()] = None,
    fact_group_id: str | None = None,
    model_fact_group: Annotated[list[str] | None, Query()] = None,
    expected_deployed_version_id: str | None = None,
    include_target_availability: bool = False,
    include_glossary_descriptions: bool = False,
    include_measure_expressions: bool = False,
    include_composite_operands: bool = False,
    include_jdbc_fields: bool = False,
    include_physical_disclosure: bool = False,
    current_user: CurrentUser = Depends(
        require_capability_or_service_scope("query", SCOPE_POCKET_REFRESH, alternative_capability="explore")
    ),
) -> _owner_api_query_contracts.CatalogueFieldSurface:
    """Catalogue identities from one non-executing persona star explain.

    A separate response is needed because a cached field list must not cache an
    explain route decision: materialization health can change independently.
    All misses re-enter the ordinary governed explain path in-process.
    """
    auth_middleware.enforce_model_scope(current_user, model_id)
    if (include_glossary_descriptions and isinstance(current_user, CurrentEmbedUser)
            and "explore" not in current_user.capabilities):
        await require_capability("chat")(current_user)
    model_fact_groups = _parse_model_personas(model_fact_group or [], label="model_fact_group")
    async for db in _owner_db_session.get_tenant_db(current_user.tenant_id):
        model = await _owner_auth_project_access.load_authorized_model(
            db, current_user, model_id=model_id, min_role="viewer",
            # These inspection options require the metadata viewer entitlement.
            service_scope_verified=not (
                include_target_availability or include_glossary_descriptions or include_composite_operands
                or include_jdbc_fields
            ),
        )
        if model.deployed_version_id is None:
            raise HTTPException(status_code=409, detail="Model is not deployed")
        if expected_deployed_version_id is not None and str(model.deployed_version_id) != expected_deployed_version_id:
            raise HTTPException(status_code=409, detail="Deployed model changed; reload its field surface")
        persona = await security_persona_gate.resolve_execution_persona(
            db, current_user=current_user, model_id=model_id,
            requested_persona_id=persona_id,
        )
        include_declared_targets = False
        if include_target_availability:
            try:
                await _owner_auth_project_access.ensure_project_model_access(
                    db, current_user, project_id=model.project_id, model_id=model.id, min_role="modeler",
                )
                include_declared_targets = True
            except HTTPException as exc:
                if exc.status_code != 403:
                    raise
        composite_operand_models: dict[str, list[str]] | None = {} if include_composite_operands else None
        surface, local_scope = await _owner_api_field_surface.persona_field_surface(
            db, current_user=current_user, model=model, persona=persona,
            model_persona=model_persona,
            fact_group_id=fact_group_id, model_fact_groups=model_fact_groups,
            **({"include_declared_targets": True} if include_declared_targets else {}),
            **({"composite_operand_models": composite_operand_models} if include_composite_operands else {}),
        )
        payload = _owner_api_query_contracts.CatalogueFieldSurface.model_validate(surface, from_attributes=True)
        payload.cacheable_with_model_revision = local_scope
        payload.catalogue_hidden_measures = surface._catalogue_hidden_measures
        if composite_operand_models is not None:
            payload.composite_operand_models = composite_operand_models
        disclose_expressions = include_measure_expressions and await may_disclose_physical_sql(
            db, current_user, project_id=model.project_id, model_id=model.id,
        )
        if include_physical_disclosure:
            # Physical lineage is authoring information. It is released only to
            # a caller entitled to it, querying through an unrestricted
            # (default or Technical) effective persona, however it was chosen.
            payload.physical_metadata_disclosed = (
                persona is None or bool(persona.includes_hidden_columns)
            ) and await may_disclose_physical_sql(
                db, current_user, project_id=model.project_id, model_id=model.id,
            )
        if disclose_expressions or include_glossary_descriptions or include_jdbc_fields:
            from src.semantic.snapshot_resolver import require_deployed_shape

            shape = await require_deployed_shape(model, db)
        if include_jdbc_fields:
            payload.jdbc_fields = await _owner_api_field_surface.jdbc_catalogue_fields(
                db, model.project_id, shape, surface,
            )
        if disclose_expressions:
            from shared.schemas.measure_kinds import is_calculated

            admitted = set(surface.measures)
            payload.measure_expressions = {
                str(m.id): m.expression for m in (getattr(shape, "measures", None) or ())
                if str(m.id) in admitted and is_calculated(m) and getattr(m, "expression", None)
            }
        if include_glossary_descriptions:
            from shared.semantic.published_glossary import glossary_descriptions

            available = {(row.kind, row.id) for row in surface.targets if row.status == "available"}
            payload.glossary_descriptions = glossary_descriptions(
                shape.glossary_metadata if shape else {}, available,
            )
        if not include_target_availability:
            payload.targets = []
        return payload


@router.get("/models/{model_id}/public-glossary-surface", response_model=FieldSurface)
async def public_glossary_surface(
    model_id: uuid.UUID,
    expected_persona_id: uuid.UUID,
    expected_deployed_version_id: uuid.UUID,
    caller: CurrentServiceUser = Depends(require_service_scope(SCOPE_PUBLIC_GLOSSARY_SURFACE)),
) -> FieldSurface:
    """Bind an anonymous glossary audience to its model's live publication policy."""
    async for db in _owner_db_session.get_tenant_db(caller.tenant_id):
        model = await load_authorized_model(db, caller, model_id=model_id, service_scope_verified=True)
        if (
            model.deployed_version_id != expected_deployed_version_id
            or model.public_glossary_policy.get("persona_id") != str(expected_persona_id)
        ):
            raise HTTPException(status_code=409, detail="Public glossary changed; reload it")
        persona = await db.scalar(select(Persona).where(
            Persona.id == expected_persona_id, Persona.model_id == model_id,
        ))
        if persona is not None and not widens_visibility(persona):
            # The service token authenticates the hop. Binding uses a model-locked
            # anonymous subject with no human roles, claims or foreign-model grants.
            audience = CurrentEmbedUser(
                user_id="public-glossary", email="", tenant_id=caller.tenant_id,
                model_ids=[str(model_id)], persona_id=str(persona.id),
            )
            try:
                surface, _ = await _owner_api_field_surface.persona_field_surface(
                    db, current_user=audience, model=model, persona=persona,
                )
                return surface
            except HTTPException as exc:
                if exc.status_code != 403:
                    raise
        return FieldSurface(
            model_id=str(model_id), deployed_version_id=str(expected_deployed_version_id),
            measures=[], dimensions=[], hierarchies=[],
        )


@router.post("/discover/members", response_model=DiscoverMembersResponse)
async def discover_members(
    body: DiscoverMembersRequest,
    current_user: CurrentUser = Depends(require_capability("query")),
    x_simulate_principal: Annotated[str | None, Header(alias="X-Tessallite-Simulate-Principal")] = None,
    x_simulate_roles: Annotated[str | None, Header(alias="X-Tessallite-Simulate-Roles")] = None,
    x_simulate_groups: Annotated[str | None, Header(alias="X-Tessallite-Simulate-Groups")] = None,
    x_simulate_claims: Annotated[str | None, Header(alias="X-Tessallite-Simulate-Claims")] = None,
    request: Request = None,
) -> DiscoverMembersResponse:
    await check_rate_limit(current_user, gateway_request=request)
    # Bug-8362: admin simulate-as, exactly as /execute and /explain: the
    # simulated principal for row security and the simulated identity for
    # persona resolution. Non-admins and embed sessions get 403; a simulated
    # user is entitled only by its own stated roles, so it can never widen.
    principal = resolve_principal(
        current_user, x_simulate_principal, x_simulate_roles,
        x_simulate_groups, x_simulate_claims,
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
            # Bug-8529: this route has no BoundQuery until _handle_discover_members
            # binds the synthetic request. Keep the same pre-execution logging
            # contract as /execute, /headless/query, and /plugin/execute for
            # authorization, persona, bind, and route-stage HTTP failures.
            _preexec_start = time.monotonic()
            effective_persona = None
            try:
                auth_middleware.enforce_model_scope(current_user, body.model_id)
                model = await _owner_auth_project_access.load_authorized_model(
                    db, current_user, model_id=body.model_id, min_role="viewer"
                )
                effective_user = persona_current_user_for_principal(
                    current_user, principal, simulated=_simulated,
                )
                effective_persona = await security_persona_gate.resolve_execution_persona(
                    db,
                    current_user=effective_user,
                    model_id=body.model_id,
                    requested_persona_id=body.persona_id,
                )
                if _simulated:
                    await record_impersonation(
                        db, actor=current_user, model_id=model.id, project_id=model.project_id,
                        principal=principal, persona_id=effective_persona.id if effective_persona else None,
                        operation="discover_members",
                    )
                domain = await _owner_api_shared_member_execute._conformed_member_domain(
                    body, db, model=model, current_user=current_user,
                    effective_user=effective_user, persona=effective_persona,
                    principal=principal,
                )
                if domain is not None:
                    return domain
                return await api_discover_members._handle_discover_members(
                    body, db,
                    current_user=current_user,
                    persona=effective_persona,
                    principal=principal,
                )
            except HTTPException as _exc:
                if not getattr(_exc, "_tessallite_failure_logged", False):
                    await _owner_api_query_failure_log._log_preexec_failure(
                        db,
                        current_user.email,
                        current_user.tenant_id,
                        f"DISCOVER_MEMBERS({body.dimension_name})",
                        "discover_members",
                        _exc,
                        _preexec_start,
                        persona_id=(
                            effective_persona.id if effective_persona is not None else None
                        ),
                        client_kind="discover_members",
                    )
                raise
