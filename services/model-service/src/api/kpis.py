"""KPI CRUD + evaluate + validate routes."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from decimal import Decimal, InvalidOperation
import logging
import math
import operator
import re
import time
from collections.abc import Iterable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import Annotated, Literal, NamedTuple
from shared.schemas.measure_kinds import default_aggregation, is_composite
from src.api._field_surface import catalogue_surface, requested_query_scope
from src.auth.forwarding import forward_user_token
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from httpx import RequestError
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func as sa_func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from shared.audit.logger import audit_required
from shared.cache.result_cache import ResultCache
from shared.security.persona_resolver import persona_allowed_ids
from shared.semantic.calendar_utils import prior_period_date
from shared.config.bootstrap import system_snapshot_get
from shared.config.query_wait import source_query_wait_seconds
from shared.config.settings import get_settings
from shared.middleware.action_throttle import consume_action_quota
from shared.db.models import (
    KPI,
    KPILatest,
    KPISnapshot,
    Dimension,
    KPIUsage,
    KPIVersion,
    Measure,
    Model,
    ModelColumn,
    ModelParameter,
    NamedSet,
    Persona,
    Project,
    RowSecurityRule,
)
from shared.db.model_draft_revision import discard_draft_change
from shared.db.session import get_tenant_db
from shared.error_sanitizer import CLIENT_MESSAGES, SOURCE_QUERY_TIMED_OUT
from shared.schemas.domains.governance_advanced import validate_kpi_reduction_agg
from shared.schemas.pydantic_models import (
    CertifyRequest,
    DeprecateRequest,
    EntityUsageCreate,
    EntityUsageResponse,
    KPIAdhocRequest,
    KPIBatchRequest,
    KPIBatchResponse,
    KPICreate,
    KPIEvaluateResponse,
    KPIResponse,
    KPISnapshotResponse,
    KPITrendPoint,
    KPIUpdate,
    KPIValidateExpressionRequest,
    KPIValidationDiagnostic,
    KPIValidationResponse,
    VersionResponse,
)
from shared.middleware.internal_bypass import (
    INTERNAL_BYPASS_HEADER,
    internal_request_headers,
    is_internal_request_header,
)
from shared.semantic.kpi_targets import (
    KPI_TARGET_FIELDS,
    normalize_kpi_target,
    normalize_kpi_target_update,
    normalize_saved_kpi_target,
    saved_target_expression,
    sync_business_target,
)
from shared.semantic.kpi_dependency import (
    KPINode,
    analyse_dependencies,
    build_graph,
    connected_kpi_names,
    extract_kpi_references,
    get_evaluation_order_for_kpi,
    topological_sort,
)
from shared.semantic.kpi_expression import (
    KPIExpressionError, extract_measure_names,
    parse_kpi_expression, same_kpi_expression, text_literal_source, validate_expression,
)
from shared.semantic.kpi_formatter import CURRENCY_FORMAT_TOKENS, serialize_kpi_number, value_str_if_needed
from shared.semantic.pg_numeric import NumericError, numeric_checked
from src.kpi_business_builder import (
    GuidedDateScopeError,
    business_definition_direction,
    compiled_scope_for_evaluation,
    relative_filter_dimension_ids,
    relative_filters_to_recompile,
    time_window_dimension_id,
)
from src.kpi_numeric import KpiArithmeticError, calculate, kpi_number
from src.kpi_time_context import (
    KpiSourceTime, active_time_context, bind_time_context, depends_on_reference_time,
)
from shared.auth.project_access import load_authorized_model, load_scoped_record
from shared.auth.jwt import decode_access_token
from shared.auth.middleware import (
    enforce_kpi_model_scope,
    CurrentEmbedUser, _build_user_from_payload,
    _validate_embed_session, _validate_regular_session, require_service_scope,
)
from shared.security.predicate_compiler import Principal
from shared.semantic.kpi_catalogue import (
    KPINativeMetadata, native_kpi_metadata, scoped_kpi_value_measure_name, single_kpi_measure_name,
)
from src.deployed_metadata import authoring_response, deployed_family
from src.api._persona_scope import resolve_effective_persona
from src.api._population_scope import effective_row_security_narrows
from src.api._validator_unavailable import router_refusal_text
from src.api.logs import query_activity_scope
from src.api.named_set_visibility import probe_binds, probe_binds_batch
from src.api._model_lock import acquire_model_definition_lock
from src.api._scope import (
    ensure_model_in_project,
    ensure_ref_in_model,
    purge_entity_soft_references,
    scoped_select,
)
from src.auth.middleware import CurrentUser, CurrentServiceUser, get_current_user, require_capability_or_service_scope
from src.auth.pat import require_directory_account, resolve_pat_access
from shared.auth.service_principal import (
    SCOPE_KPI_CATALOGUE_FRESHNESS,
    SCOPE_KPI_EVALUATE,
    SCOPE_KPI_QUERY_EXECUTE,
)
# Bug-8453: the single definition of the /execute row-security contract.
from shared.security.execute_contract import (
    ROW_SECURITY_DENY_ALL_RULE_ID as _SHARED_DENY_ALL_RULE_ID,
    row_security_denied_all as _shared_denied_all,
    security_rules_from_execute_response,
)
from src.kpi_threshold import (
    absolute_value_default_bands, get_preset_bands, list_presets,
    serialize_bands, validate_bands,
)
from src.auth.rbac import caller_has_role, require_role
from src.kpi_cache import get_kpi_cache
from shared.semantic.measure_numeric_type import NumericMemberType
from src.kpi_native_types import deployed_kpi_native_metadata, deployed_measure_metadata
from src.kpi_deploy_resolver import (
    build_served_kpi,
    KpiSnapshotInvalidError,
    ResolvedKpi,
    Withheld,
    resolve_served_filter_metadata,
    resolve_kpi_model_fiscal_month,
    resolve_kpi_reduction_calendar,
    resolve_served_kpi,
    resolve_served_kpis,
    deployed_kpi_ids_by_name,
    deployed_kpi_parent_graph,
    ServedSemanticRows,
    resolve_served_semantic_rows,
)
from src.kpi_compiler import (
    CompilerContext,
    KPIUnsupportedAggregationError,
    KPIUnsupportedCalendarError,
    KPIUnsupportedPriorPeriodError,
    compile_expression,
    calendar_period_start_sql,
    canonical_guided_period_formula,
    classify_period_expression,
    effective_kpi_formula,
    expression_has_time_intelligence,
    resolve_ti_decomposition,
    window_end_anchor_sql,
)
from src.kpi_date_expression import exclusive_date_end_sql, shift_window_end_sql
from src.kpi_composite import (
    COMPOSITE_STATUS_ERROR,
    COMPOSITE_STATUS_RESTRICTED,
    CompositeResult,
    build_composite_children,
    evaluate_composite,
    get_normalisation_config,
)
from src.kpi_evaluator import (
    EvaluationContext,
    KpiEvaluationError,
    MeasureValueProvider,
    evaluate_kpi as run_evaluation_pipeline,
)

log = logging.getLogger(__name__)
_settings = get_settings()
_kpi_dry_run_sql: ContextVar[list[str] | None] = ContextVar("kpi_dry_run_sql", default=None)
_kpi_result_lineage: ContextVar[list[list[dict[str, str]] | None] | None] = ContextVar(
    "kpi_result_lineage", default=None,
)
# Bug-9453: the caller's model parameters (``app.<name>`` session variables, as
# an XMLA Execute's <Parameters> supplies them). Request-scoped: every query a
# KPI evaluation sends through ``_execute_via_router`` carries them, so a KPI
# cell is scoped by the same parameters as the rest of the caller's query. The
# router owns their validation and application. A parameter-scoped value is
# never read from or written to the shared KPI caches.
_kpi_session_vars: ContextVar[dict[str, str] | None] = ContextVar(
    "kpi_session_vars", default=None,
)
# Request-local transport only; query-router owns every group/persona verdict.
# Inherits into evaluation's existing tasks; reset by the endpoint dependency.
_kpi_query_scope: ContextVar[dict | None] = ContextVar("kpi_query_scope", default=None)
_kpi_history_actor: ContextVar[CurrentUser | None] = ContextVar("kpi_history_actor", default=None)
_kpi_history_verdicts: ContextVar[dict[tuple[str, str, str], bool] | None] = ContextVar(
    "kpi_history_verdicts", default=None,
)
_kpi_history_service_authority: ContextVar[bool] = ContextVar(
    "kpi_history_service_authority", default=False,
)


def _kpi_transport_scope() -> dict:
    return {key: value for key, value in (_kpi_query_scope.get() or {}).items()
            if not key.startswith("_") and value}


async def _requested_kpi_scope(
    scope: Annotated[dict, Depends(requested_query_scope)],
    current_user: CurrentUser = Depends(get_current_user),
):
    token = _kpi_query_scope.set(dict(scope))
    actor_token = _kpi_history_actor.set(current_user)
    verdicts_token = _kpi_history_verdicts.set({})
    service_token = _kpi_history_service_authority.set(False)
    try:
        with bind_time_context():
            yield
    finally:
        _kpi_history_service_authority.reset(service_token)
        _kpi_history_verdicts.reset(verdicts_token)
        _kpi_history_actor.reset(actor_token)
        _kpi_query_scope.reset(token)


def _admit_kpi_deployment(model: Model, expected_epoch: int | None) -> tuple[UUID, int] | None:
    scope = _kpi_query_scope.get() or {}
    expected_version = (scope.get("_field_surface") or {}).get("deployed_version_id")
    if expected_version is None and expected_epoch is None:
        return None
    version, epoch = model.deployed_version_id, model.deploy_epoch
    if (
        version is None
        or (expected_version is not None and str(version) != expected_version)
        or (expected_epoch is not None and epoch != expected_epoch)
    ):
        raise HTTPException(status_code=409, detail="Deployed model changed during KPI evaluation")
    return version, epoch


async def _require_current_kpi_deployment(db, model_id: UUID, expected: tuple[UUID, int]) -> None:
    # Read fresh scalars instead of getting an identity-mapped Model again.
    current = (await db.execute(
        select(Model.deployed_version_id, Model.deploy_epoch).where(Model.id == model_id)
    )).one_or_none()
    if current != expected:
        raise HTTPException(status_code=409, detail="Deployed model changed during KPI evaluation")


# Process-local, bounded verdict hints. The deployed snapshot is the definition
# authority; policy is read at admission. A changed deploy, policy, principal or
# definition key misses. No TTL; each process starts empty. Drafts bypass it.
_KPI_VISIBILITY_CACHE: dict[tuple, tuple[float, bool]] = {}

# Bug-7219: CRUD helper functions extracted to kpi_crud_helpers.py.
# Re-exported here so existing imports (from src.api.kpis import X) work.
from src.api.kpi_crud_helpers import (  # noqa: E402
    _ALLOWED_CERTIFICATION_STATUSES,
    _CLOSER_RATIO_BANDS,  # noqa: F401 - re-export; tests/test_kpi_threshold.py imports it from here
    _DEFINITION_FIELDS,
    _coerce_closer_absolute,
    _enforce_kpi_create_certification_guard,
    _expression_kpi_references,
    _is_time_dimension,
    _kpi_definition_references,
    _kpi_rename_refusal,
    _kpi_snapshot_dict,
    _rename_kpi_references,
    _renamed_kpi_expression,
)


async def _ensure_kpi_model_scope(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
) -> None:
    # Bug-7774: service tokens carrying SCOPE_KPI_EVALUATE bypass human RBAC
    # binding checks (which categorically reject service users after AUTH-RR-01).
    # The service token is scoped and the endpoint body validates it further via
    # require_capability_or_service_scope. We still verify the model exists and
    # belongs to the project (fail-closed) but skip binding-based role checks.
    if isinstance(current_user, CurrentServiceUser):
        scopes = getattr(current_user, "service_scopes", None) or []
        if SCOPE_KPI_EVALUATE in scopes:
            enforce_kpi_model_scope(current_user, model_id)
            async for db in get_tenant_db(current_user.tenant_id):
                model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
                return
            raise HTTPException(status_code=500, detail="DB session exhausted")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Service token does not carry KPI evaluate scope",
        )
    async for db in get_tenant_db(current_user.tenant_id):
        # Path IDs are caller-controlled. Prove the model's canonical parent
        # before RBAC bindings or route bodies (locks, writes, audit, commit).
        await ensure_model_in_project(
            db, project_id=project_id, model_id=model_id,
        )
        await load_authorized_model(
            db,
            current_user,
            project_id=project_id,
            model_id=model_id,
            min_role="viewer",
        )
        return
    raise HTTPException(status_code=500, detail="DB session exhausted")


router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/kpis",
    tags=["kpis"],
    dependencies=[Depends(_ensure_kpi_model_scope)],
)
internal_router = APIRouter(prefix="/internal/kpi-catalogue", tags=["internal"])


# The CRUD expression-scope guard remains in kpi_crud_helpers.py (Bug-7219).


# Bug-10263 / Bug-10266: a KPI definition served from the deployed snapshot
# names fields as deployed, so its measures, dimensions and time column resolve
# from that snapshot (``served_model`` is the deployed model that supplied the
# definition). The live draft is the authority only for a draft (builder)
# evaluation, where ``served_model`` is None or the model is undeployed; the
# draft branches below keep their original reads.


async def _kpi_served_rows(db, served_model: Model | None) -> ServedSemanticRows | None:
    """Deployed measures/dimensions for a served definition, else None."""
    if served_model is None:
        return None
    try:
        return await resolve_served_semantic_rows(db, served_model)
    except KpiSnapshotInvalidError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"{KpiSnapshotInvalidError.error_code}: {exc}",
        )


async def _kpi_measure_rows(
    db, model_id: UUID, served: ServedSemanticRows | None,
) -> list[Measure]:
    if served is not None:
        return served.measures
    return list((await db.execute(
        select(Measure).where(Measure.model_id == model_id)
    )).scalars().all())


async def _kpi_policy_fingerprint(
    db, persona_id: str, current_user: CurrentUser | None = None,
) -> str:
    """Version the policy inputs to the router's persona bind verdict."""
    from src.api.personas import _restricted_columns_by_persona

    persona = await db.get(Persona, UUID(persona_id))
    if persona is None:
        raise ValueError("Persona no longer exists")
    restricted = await _restricted_columns_by_persona(db, [persona.id])
    rules = (await db.execute(
        select(RowSecurityRule).where(RowSecurityRule.model_id == persona.model_id)
    )).scalars().all()
    policy = {
        "measures": persona_allowed_ids(persona, "measure") or [],
        "dimensions": persona_allowed_ids(persona, "dimension") or [],
        "hierarchies": persona_allowed_ids(persona, "hierarchy") or [],
        "filters": persona.default_filters or {},
        "hidden": bool(persona.includes_hidden_columns),
        "bypass_rls": bool(persona.bypass_row_security),
        "restricted_columns": sorted(str(x) for x in restricted.get(persona.id, [])),
        "rls_policy": _kpi_rls_policy_rows(rules),
    }
    if current_user is not None and not persona.bypass_row_security:
        active = [rule for rule in rules if rule.is_enabled]
        principal = Principal.from_current_user(current_user)
        role_rules = [rule for rule in active if rule.rule_type == "role_predicate"]
        claim_names = sorted({
            rule.attribute_claim_name for rule in role_rules
            if rule.attribute_source in ("saml_claim", "oidc_scope")
            and rule.attribute_claim_name
        })
        policy["rls_principal"] = {
            "roles": sorted(principal.roles) if role_rules else [],
            "groups": sorted(principal.groups) if any(
                rule.attribute_source == "idp_group" for rule in role_rules
            ) else [],
            "claims": {name: principal.claims.get(name) for name in claim_names},
            "user_identity": principal.user_identity if any(
                rule.rule_type == "user_mapping" for rule in active
            ) else None,
        }
    return hashlib.sha256(json.dumps(policy, sort_keys=True, default=str).encode()).hexdigest()


def _kpi_rls_policy_rows(rules: list[RowSecurityRule]) -> list[tuple]:
    return sorted((
        str(rule.id), rule.name, rule.dimension_path, rule.rule_type,
        rule.predicate_expression, rule.applies_to_roles,
        str(rule.mapping_table_id), rule.mapping_user_column,
        rule.mapping_value_column, rule.is_enabled,
        rule.attribute_source, rule.attribute_claim_name,
    ) for rule in rules)


async def _kpi_catalogue_fingerprint(db, model: Model, persona_id: str | None,
                                     current_user: CurrentUser) -> str:
    """Version live XMLA publication and policy inputs to metadata reuse."""
    rows = (await db.execute(
        select(KPI.id, KPI.is_deployed, KPI.updated_at).where(KPI.model_id == model.id)
    )).all()
    publication = sorted((str(id_), bool(published), str(updated))
                         for id_, published, updated in rows)
    set_rows = (await db.execute(
        select(
            NamedSet.id, NamedSet.certification_status, NamedSet.replacement_id,
            NamedSet.owner_user_id, NamedSet.updated_at,
        ).where(NamedSet.model_id == model.id)
    )).all()
    named_set_publication = sorted(
        (str(id_), status, str(replacement_id), owner_user_id, str(updated))
        for id_, status, replacement_id, owner_user_id, updated in set_rows
    )
    if persona_id:
        policy = await _kpi_policy_fingerprint(db, persona_id, current_user)
    else:
        # A persona-less bind still runs through the router's live RLS policy.
        rules = (await db.execute(select(RowSecurityRule).where(
            RowSecurityRule.model_id == model.id,
        ))).scalars().all()
        principal = Principal.from_current_user(current_user)
        policy = (
            _kpi_rls_policy_rows(rules), principal.user_identity, sorted(principal.roles),
            sorted(principal.groups), principal.claims, principal.unmatched_role_coverage_exempt,
        )
    # The named-set owner uses this same live binding to include draft sets.
    can_see_drafts = await caller_has_role(
        db, current_user, model.project_id, "modeler", model.id,
    )
    payload = (str(model.deployed_version_id), model.deploy_epoch, model.security_epoch,
               publication, named_set_publication, policy, can_see_drafts)
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


async def _kpi_expression_binds_for_persona(
    expression: str, *, model: Model, bearer: str, persona_id: str | None,
    measure_map: dict[str, Measure], ctx: EvaluationContext,
    leg_kwargs: dict, where_clause: str | None,
    statements_sink: list[str] | None = None,
    bind_on_calendar_refusal: bool = True,
) -> bool:
    """Dry-run the evaluation leg and bind every emitted SQL statement."""
    parse_kpi_expression(expression)
    statements: list[str] = []
    token = _kpi_dry_run_sql.set(statements)
    try:
        result = await _evaluate_expression_via_sql(
            expression, model.id, model.slug, bearer, measure_map, ctx,
            security_sink=set(), sql_sink=statements,
            bind_on_calendar_refusal=bind_on_calendar_refusal,
            **{key: value for key, value in leg_kwargs.items() if key != "sql_sink"},
        )
    finally:
        _kpi_dry_run_sql.reset(token)
    if result is _COMPILER_UNSUPPORTED:
        if expression_has_time_intelligence(expression):
            time_column = leg_kwargs.get("time_column")
            if not time_column:
                return False
            statements.append(f"SELECT {_safe_ident(time_column)} FROM {_safe_ident(model.slug)} LIMIT 0")
        for name in extract_measure_names(expression):
            measure = measure_map.get(name)
            statements.append(_measure_value_sql(
                name, model.slug,
                default_aggregation(measure) if measure else "sum",
                where_clause,
            ))
    elif result is _TI_NO_TIME_DIMENSION or _is_evaluation_failure(result):
        return False
    if statements_sink is not None:
        statements_sink.extend(statements)
        return True
    for statement in dict.fromkeys(statements):
        if not await probe_binds(
            model_id=model.id, sql=statement,
            persona_id=persona_id, bearer=bearer, client_kind="kpi",
            **_kpi_transport_scope(),
        ):
            return False
    return True


class _KpiBindProof(NamedTuple):
    """Router statements a KPI must bind, or a verdict settled without them."""
    verdict: bool | None
    statements: tuple[str, ...]
    cache_key: tuple | None


async def _kpi_binds_for_persona(
    kpi: KPI, *, db, model: Model, persona_id: str | None, bearer: str,
    kpis_by_id: dict[UUID, KPI], measures: list[Measure],
    served_rows: ServedSemanticRows | None = None,
    policy_fingerprint: str | None = None,
    current_user: CurrentUser | None = None,
    cache_verdict: bool = True,
    draft_preview: bool = False,
    bind_on_calendar_refusal: bool = True,
) -> bool:
    """Prove persona binding independently of calendar support.

    A strict definition validation can also require a supported calculation.
    """
    proof = await _kpi_bind_proof(
        kpi, db=db, model=model, persona_id=persona_id, bearer=bearer,
        kpis_by_id=kpis_by_id, measures=measures, served_rows=served_rows,
        policy_fingerprint=policy_fingerprint, current_user=current_user,
        cache_verdict=cache_verdict, draft_preview=draft_preview,
        bind_on_calendar_refusal=bind_on_calendar_refusal,
    )
    (verdict,) = await _settle_kpi_bind_proofs(
        [proof], model=model, persona_id=persona_id, bearer=bearer, served_rows=served_rows,
    )
    return verdict


async def _kpi_bind_proof(
    kpi: KPI, *, db, model: Model, persona_id: str | None, bearer: str,
    kpis_by_id: dict[UUID, KPI], measures: list[Measure],
    served_rows: ServedSemanticRows | None,
    policy_fingerprint: str | None,
    current_user: CurrentUser | None,
    cache_verdict: bool,
    draft_preview: bool,
    bind_on_calendar_refusal: bool,
) -> _KpiBindProof:
    """Collect the statements that prove every evaluation node of ``kpi``."""
    by_name = {candidate.name: candidate for candidate in kpis_by_id.values()}
    fingerprint = _kpi_dependency_cache_version(kpi, by_name, kpis_by_id, None)
    if current_user is None:
        # Recursive evaluation callers may carry only the bearer. A PAT or
        # legacy human JWT cannot supply a current directory subject for the
        # shared verdict cache. Its bind goes to the live router.
        try:
            payload = decode_access_token(bearer)
            if payload.get("pat_session") is False or payload.get("aud") in ("embed", "service"):
                current_user = _build_user_from_payload(payload)
        except Exception:
            current_user = None
    if policy_fingerprint is None and persona_id is None:
        # There is no persona row whose state can version the ambient/default
        # router policy. This placeholder is never cacheable below.
        policy_fingerprint = ""
    if policy_fingerprint is None:
        try:
            policy_fingerprint = await _kpi_policy_fingerprint(
                db, persona_id, current_user,
            )
        except Exception as exc:
            log.warning("KPI policy fingerprint unavailable for %s: %s", kpi.id, exc)
            raise HTTPException(status_code=503, detail="KPI visibility proof unavailable") from exc
    principal = Principal.from_current_user(current_user) if current_user is not None else None
    principal_key = ResultCache.make_principal_hash({
        "user_id": current_user.user_id,
        "user_identity": principal.user_identity,
        "role": current_user.role,
        "roles": sorted(principal.roles),
        "groups": sorted(principal.groups),
        "claims": principal.claims,
    }) if principal is not None else None
    key = (
        str(current_user.tenant_id), principal_key, str(model.id),
        str(getattr(model, "deployed_version_id", None)),
        str(getattr(model, "deploy_epoch", 0)), persona_id,
        policy_fingerprint, fingerprint, bind_on_calendar_refusal,
    ) if current_user is not None and getattr(model, "deployed_version_id", None) else None
    if (persona_id is None or _kpi_transport_scope() or not cache_verdict
            or _has_cross_model_measure(measures)):
        key = None  # scoped/foreign policy belongs to the live router, not this hint
    hit = _KPI_VISIBILITY_CACHE.get(key) if key is not None else None
    if hit is not None:
        return _KpiBindProof(hit[1], (), None)

    statements: list[str] = []

    measure_map = {measure.name: measure for measure in measures}
    measures_by_id = {measure.id: measure for measure in measures}
    children: dict[UUID, list[KPI]] = {}
    for candidate in kpis_by_id.values():
        if candidate.parent_kpi_id is not None:
            children.setdefault(candidate.parent_kpi_id, []).append(candidate)

    async def node_binds(node: KPI, path: frozenset[UUID]) -> bool:
        if node.id in path:
            return False
        path = path | {node.id}
        legacy_value_id = getattr(node, "value_measure_id", None)
        if not node.expression and node.kpi_type != "composite" and not legacy_value_id:
            return False
        ctx = await _build_evaluation_context(node, db, model.id)
        definition = node.business_definition
        dimension_id = node.time_dimension_id
        try:
            dimension_id = _calculation_time_dimension_id(definition, dimension_id)
        except KPIUnsupportedCalendarError:
            if not bind_on_calendar_refusal:
                return False
            # Decomposed evaluation can replace the authored window predicate.
            # Bind both original date operands before exposing the definition.
            for operand in (dimension_id, time_window_dimension_id(definition)):
                name = await _resolve_time_column(db, operand, model.id, served_rows)
                if name is None:
                    return False
                statements.append(f"SELECT {_safe_ident(name)} FROM {_safe_ident(model.slug)} LIMIT 0")
        try:
            calendars = await _kpi_calendars(
                db, model, definition, served_rows, draft_preview,
                calculation_dimension_id=dimension_id,
            )
            scope = await _business_scope_for_evaluation(
                db, model, definition if isinstance(definition, dict) else {},
                draft_preview=draft_preview, parameter_overrides=False,
                calendars=calendars, bind_only=bind_on_calendar_refusal,
            )
        except (GuidedDateScopeError, KPIUnsupportedCalendarError):
            return False
        if scope is None:
            return False
        canonical = canonical_guided_period_formula(node.expression, node.business_definition)
        scope = {**scope, **canonical}
        filters = scope.get("filter_predicates") or []
        window = scope.get("time_window_predicates") or []
        where_clause = scope.get("where_clause")
        calendar_type, fiscal_year_start_month = calendars.get(str(dimension_id), (None, None))
        kwargs = dict(
            time_column=await _resolve_time_column(db, dimension_id, model.id, served_rows),
            calendar_type=calendar_type,
            fiscal_year_start_month=fiscal_year_start_month,
            use_bound_calendar=str(dimension_id) in calendars,
            at_grain=node.at_grain, non_additive_agg=node.non_additive_agg,
            carry_forward=node.carry_forward, inner_agg=node.inner_agg,
            inner_grain=node.inner_grain, outer_agg=node.outer_agg,
            persona_id=persona_id, where_clause=where_clause,
            filter_where_clause=" AND ".join(filters) if filters else None,
            time_where_clause=" AND ".join(window) if window else None,
            guided_formula_expression=scope.get("expression"),
            ti_type=scope.get("ti_type"), ti_grain=scope.get("ti_grain"),
            ti_n_periods=scope.get("ti_n_periods"),
            base_expression=scope.get("base_expression"),
            time_window_start_sql=scope.get("time_window_start_sql"),
            time_window_end_sql=scope.get("time_window_end_sql"),
            time_window_end_inclusive=scope.get("time_window_end_inclusive", False),
            share_type=scope.get("share_type"),
            share_dimension=scope.get("share_dimension"),
            share_n=scope.get("share_n"),
            filter_predicate_list=filters or None,
        )
        if legacy_value_id:
            legacy_value = measures_by_id.get(legacy_value_id)
            if legacy_value is None:
                return False
            statements.append(_measure_value_sql(
                    legacy_value.name, model.slug,
                    default_aggregation(legacy_value), where_clause,
                ))
        value_expression = canonical.get("expression", node.expression)
        expressions = [(value_expression, False)] if value_expression and node.kpi_type != "composite" else []
        target = _kpi_target_expression(node)
        if target:
            expressions.append((target, True))
        for expression, is_target in expressions:
            if not expression:
                return False
            if not await _kpi_expression_binds_for_persona(
                expression, model=model, bearer=bearer, persona_id=persona_id,
                measure_map=measure_map, ctx=ctx,
                leg_kwargs=_target_leg_kwargs(kwargs) if is_target else kwargs,
                where_clause=where_clause, statements_sink=statements,
                bind_on_calendar_refusal=bind_on_calendar_refusal,
            ):
                return False
            for name in extract_kpi_references(expression):
                child = by_name.get(name)
                if child is None or not await node_binds(child, path):
                    return False
        if node.target_type == "measure" and node.target_measure_id:
            target_measure = next(
                (m for m in measures if m.id == node.target_measure_id), None,
            )
            if target_measure is None:
                return False
            statements.append(_measure_value_sql(
                    target_measure.name, model.slug,
                    default_aggregation(target_measure), where_clause,
                ))
        legacy_goal_id = getattr(node, "goal_measure_id", None)
        if legacy_goal_id and node.target_type not in (
            "static", "measure", "expression", "prior_period",
        ):
            legacy_goal = measures_by_id.get(legacy_goal_id)
            if legacy_goal is None:
                return False
            statements.append(_measure_value_sql(
                    legacy_goal.name, model.slug,
                    default_aggregation(legacy_goal), where_clause,
                ))
        if node.kpi_type == "composite" and node.expression:
            parse_kpi_expression(node.expression)
            for name in extract_kpi_references(node.expression):
                referenced = by_name.get(name)
                if referenced is None or not await node_binds(referenced, path):
                    return False
        if node.kpi_type != "composite":
            return True  # only a composite takes its value from the KPIs beneath it
        members = children.get(node.id, ())
        if not members:
            # It has no value yet: report users do not see it, its author does.
            return draft_preview
        for child in members:
            if not await node_binds(child, path):
                return False
        return True

    try:
        if not await node_binds(kpi, frozenset()):
            return _KpiBindProof(False, (), key)
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("KPI bind proof unavailable for %s: %s", kpi.id, exc)
        raise HTTPException(status_code=503, detail="KPI visibility proof unavailable") from exc
    return _KpiBindProof(None if statements else True, tuple(dict.fromkeys(statements)), key)


async def _settle_kpi_bind_proofs(
    proofs: list[_KpiBindProof], *, model: Model, persona_id: str | None, bearer: str,
    served_rows: ServedSemanticRows | None,
) -> list[bool]:
    """Bind every open proof in one router request and record the verdicts.

    A KPI is visible only when every one of its statements binds.
    """
    statements = list(dict.fromkeys(
        statement for proof in proofs if proof.verdict is None for statement in proof.statements
    ))
    try:
        bound = dict(zip(statements, await probe_binds_batch(
            model_id=model.id, statements=statements,
            persona_id=persona_id, bearer=bearer,
            require_verdicts=True, client_kind="kpi",
            expected_deployed_version_id=str(model.deployed_version_id) if served_rows is not None else None,
            **_kpi_transport_scope(),
        ))) if statements else {}
    except HTTPException:
        # A definitive false verdict is a binding denial. An unavailable or
        # malformed dependency response is not denial; do not cache it.
        raise
    except Exception as exc:
        log.warning("KPI bind proof unavailable for model %s: %s", model.id, exc)
        raise HTTPException(status_code=503, detail="KPI visibility proof unavailable") from exc
    verdicts = []
    for proof in proofs:
        verdict = proof.verdict
        if verdict is None:
            verdict = all(bound[statement] for statement in proof.statements)
        if proof.cache_key is not None:
            if len(_KPI_VISIBILITY_CACHE) >= 2048:
                oldest = min(_KPI_VISIBILITY_CACHE, key=lambda item: _KPI_VISIBILITY_CACHE[item][0])
                _KPI_VISIBILITY_CACHE.pop(oldest, None)
            _KPI_VISIBILITY_CACHE[proof.cache_key] = (time.monotonic(), verdict)
        verdicts.append(verdict)
    return verdicts


async def _kpi_visibility_rows(
    db, model: Model, *, require_publication: bool = True, draft_preview: bool = False,
) -> tuple[dict[UUID, KPI], list[Measure], ServedSemanticRows | None]:
    """Load the definitions and semantic fields evaluation would serve."""
    live = list((await db.execute(
        select(KPI).where(KPI.model_id == model.id)
    )).scalars().all())
    deployed = not draft_preview and getattr(model, "deployed_version_id", None) is not None
    served = await _kpi_served_rows(db, model if deployed else None)
    if deployed:
        resolved, _ = await resolve_served_kpis(db, model, live)
        definitions = {
            item.kpi.id: item.kpi for item in resolved
            if not require_publication or _kpi_published_for_consumption(item.kpi, model)
        }
        # Required composite edges come only from the deployed graph. Live draft
        # children must not make a deployed parent disappear; a snapshot child
        # missing or unpublished in live rows makes its required parent fail closed.
        parent_by_id = await deployed_kpi_parent_graph(db, model)
        served_ids = {str(kpi_id) for kpi_id in definitions}
        missing_parents = {
            parent_id
            for child_id, parent_id in parent_by_id.items()
            if parent_id is not None and child_id not in served_ids
        }
        processed_missing_parents: set[str] = set()
        while missing_parents:
            parent_id = missing_parents.pop()
            if parent_id in processed_missing_parents:
                continue
            processed_missing_parents.add(parent_id)
            definition_id = next(
                (kpi_id for kpi_id in definitions if str(kpi_id) == parent_id), None,
            )
            if definition_id is not None:
                if definitions[definition_id].kpi_type != "composite":
                    continue  # its value does not come from the KPIs beneath it
                definitions.pop(definition_id)
            ancestor_id = parent_by_id.get(parent_id)
            if (
                ancestor_id is not None
                and ancestor_id not in processed_missing_parents
            ):
                missing_parents.add(ancestor_id)
    else:
        definitions = {item.id: item for item in live}
    measures = await _kpi_measure_rows(db, model.id, served)
    return definitions, measures, served


async def _kpi_visible_for_evaluation(
    kpi: KPI, *, db, model: Model, persona_id: str | None, bearer: str,
    require_publication: bool = True,
    draft_preview: bool = False,
) -> bool:
    if persona_id is None and not _kpi_transport_scope() and not getattr(model, "deployed_version_id", None):
        return True
    definitions, measures, served = await _kpi_visibility_rows(
        db, model, require_publication=require_publication, draft_preview=draft_preview,
    )
    definition = definitions.get(kpi.id)
    return definition is not None and await _kpi_binds_for_persona(
        definition, db=db, model=model, persona_id=persona_id, bearer=bearer,
        kpis_by_id=definitions, measures=measures, served_rows=served,
        **({"cache_verdict": False, "draft_preview": True} if draft_preview else {}),
    )


def _kpi_published_for_consumption(kpi: KPI, model: Model) -> bool:
    """Consumer authority requires a deployed snapshot and live publication.

    Call after snapshot resolution: the snapshot provides the pinned definition
    while the resolver overlays live is_deployed so explicit unpublication is
    effective immediately.
    """
    return (
        getattr(model, "deployed_version_id", None) is not None
        and bool(getattr(kpi, "is_deployed", False))
    )


class _KpiCatalogueReferences(NamedTuple):
    parent_id: UUID | None = None
    composite_value_admitted: bool = False
    native_metadata: KPINativeMetadata | None = None


async def _admitted_composite_value_refs(
    kpis: list[KPI], *, model: Model, persona_id: str | None, bearer: str, measures: list[Measure],
) -> set[UUID]:
    """Prove native member anchors that are independent of composite evaluation."""
    anchors = {
        kpi.id: name for kpi in kpis
        if kpi.kpi_type == "composite" and (name := scoped_kpi_value_measure_name(kpi.expression))
    }
    if not anchors:
        return set()
    measures_by_name = {row.name: row for row in measures}
    statements: dict[str, set[UUID]] = {}
    for kpi_id, name in anchors.items():
        if (measure := measures_by_name.get(name)) is not None:
            statement = _measure_value_sql(name, model.slug, default_aggregation(measure), None)
            statements.setdefault(statement, set()).add(kpi_id)
    if not statements:
        return set()
    verdicts = await probe_binds_batch(
        model_id=model.id, statements=list(statements), persona_id=persona_id, bearer=bearer,
        require_verdicts=True, client_kind="kpi",
        expected_deployed_version_id=str(model.deployed_version_id), **_kpi_transport_scope(),
    )
    return {
        kpi_id
        for ids, allowed in zip(statements.values(), verdicts, strict=True) if allowed
        for kpi_id in ids
    }


async def _load_visible_kpi_or_404(
    db,
    *,
    project_id: UUID,
    model_id: UUID,
    kpi_id: UUID,
    current_user: CurrentUser,
    persona_id: UUID | None = None,
    can_read_draft: bool = False,
    include_catalogue_refs: bool = False,
) -> tuple[KPI, _KpiCatalogueReferences]:
    """Load a readable KPI and the references needed by catalogue detail."""
    model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
    kpi = await load_scoped_record(db, KPI, kpi_id, model_id=model_id)
    if kpi is None:
        raise HTTPException(status_code=404, detail="KPI not found")
    # A working scope was bound against one deployment; refuse a model that has
    # since moved on, before any definition is read or binding sent.
    _admit_kpi_deployment(model, None)

    if can_read_draft:
        # Detail is the Model Builder's authoring read as well as a serving
        # endpoint. Authorized builders need the live definition for every
        # certification state, including a newly certified KPI not yet in the
        # deployed snapshot. Consumer routes resolve the deployed definition
        # independently below.
        return kpi, _KpiCatalogueReferences()

    persona = await resolve_effective_persona(
        db, current_user=current_user, model_id=model_id,
        requested_persona_id=persona_id,
    )
    # Always prove the effective caller against the deployed-snapshot-pinned
    # definition, even when no persona was explicitly requested or assigned.
    # The router binds persona=None using the request principal and live policy.
    definitions, measures, served = await _kpi_visibility_rows(db, model)
    definition = definitions.get(kpi.id)
    if definition is None or not _kpi_published_for_consumption(definition, model):
        raise HTTPException(status_code=404, detail="KPI not found")

    effective_persona_id = str(persona.id) if persona else None

    async def binds(candidate: KPI) -> bool:
        return await _kpi_binds_for_persona(
            candidate, db=db, model=model, persona_id=effective_persona_id,
            bearer=current_user.raw_token, kpis_by_id=definitions,
            measures=measures, served_rows=served, current_user=current_user,
        )

    if not await binds(definition):
        raise HTTPException(status_code=404, detail="KPI not found")
    if not include_catalogue_refs:
        return definition, _KpiCatalogueReferences()
    parent = definitions.get(definition.parent_kpi_id) if definition.parent_kpi_id is not None else None
    parent_id = parent.id if parent is not None and await binds(parent) else None
    native_ids = await _admitted_composite_value_refs(
        [definition], model=model, persona_id=effective_persona_id,
        bearer=current_user.raw_token, measures=measures,
    )
    metadata = await _deployed_kpi_catalogue_metadata(db, model, definitions.values(), root=definition)
    return definition, _KpiCatalogueReferences(
        parent_id, definition.id in native_ids, metadata.get(definition.id),
    )


@router.get("", response_model=list[KPIResponse])
async def list_kpis(
    project_id: UUID,
    model_id: UUID,
    persona_id: UUID | None = Query(default=None),
    deployed_only: bool = Query(
        default=False,
        description=(
            "When true, return only deployed KPIs. The gateway passes this for "
            "BI catalogue surfaces (XMLA MDSCHEMA_KPIS, JDBC $KPIs) so an "
            "undeployed KPI is invisible to BI clients; the model builder omits "
            "it so modellers keep seeing drafts (F-017-05)."
        ),
    ),
    current_user: CurrentUser = Depends(get_current_user),
    _: None = require_role("viewer"),
    query_scope: Annotated[None, Depends(_requested_kpi_scope)] = None,
    expected_deploy_epoch: Annotated[int | None, Query(ge=0)] = None,
    exact_name: str | None = None,
) -> list[KPIResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        query = select(KPI).where(KPI.model_id == model_id).order_by(KPI.name)

        # Effective binding controls live authoring inventory; consumers are
        # separately constrained to deployed snapshot publication and bind proof.
        # F-017-12 / Bug-8728: use the effective project/model binding, not the
        # coarse token role (mirrors list_named_sets).
        is_privileged = await caller_has_role(
            db, current_user, project_id, "modeler", model_id,
        )
        # Only an effective Model Builder/admin grant receives live authoring
        # inventory. Ordinary viewers use deployed snapshot/publication/bind
        # proof regardless of the caller-supplied deployed_only flag.
        serving_only = deployed_only or not is_privileged
        # Builder inventories use live definitions. Serving inventories below
        # are reconstructed from the deployed snapshot and bound for the caller.

        inventory_model = await db.get(Model, model_id) if serving_only else None
        if exact_name is not None and serving_only and inventory_model is None:
            kpis = []
        else:
            if exact_name is not None:
                if serving_only:
                    try:
                        ids = await deployed_kpi_ids_by_name(db, inventory_model, exact_name)
                    except KpiSnapshotInvalidError as exc:
                        raise HTTPException(status_code=409, detail=f"{exc.error_code}: {exc}") from exc
                    if not ids:
                        kpis = []
                    else:
                        result = await db.execute(query.where(KPI.id.in_(ids)))
                        kpis = list(result.scalars().all())
                else:
                    result = await db.execute(query.where(KPI.name == exact_name))
                    kpis = list(result.scalars().all())
            else:
                result = await db.execute(query)
                kpis = list(result.scalars().all())

        # F-017-01 / F-013-04: BI catalogue surfaces (XMLA MDSCHEMA_KPIS, JDBC
        # $KPIs) request deployed_only. Ordinary viewers also take this path,
        # regardless of their query flag. The DEFINITION each client
        # sees must come from the deployed model snapshot, not the live row —
        # an undeployed edit must never reach a BI client until model deploy.
        # Resolve each deployed KPI's served definition from the snapshot;
        # withhold any KPI absent from the deployed version; fail closed on an
        # invalid snapshot. Authorized builder surfaces keep seeing live drafts.
        # Bug-8712: the guard is `if serving_only`, NOT `if serving_only and
        # kpis`. With the empty-list short-circuit, a model whose deployed
        # snapshot is missing or malformed returned HTTP 200 with an empty list
        # whenever no live row survived the filters above, while the named-set
        # family (`list_named_sets`) failed closed with 409 on the same broken
        # snapshot. Two surfaces of the same deploy authority disagreed about
        # the same model, and the BI client saw "this model has no KPIs"
        # instead of a diagnosable error. Resolving an empty list is cheap and
        # still validates the authority.
        served_model: Model | None = None
        if serving_only:
            model = inventory_model
            if expected_deploy_epoch is not None and (
                model is None or model.deploy_epoch != expected_deploy_epoch
            ):
                raise HTTPException(status_code=409, detail="Model changed during KPI inventory")
            if model is not None:
                served_model = model
                try:
                    resolved, _withheld = await resolve_served_kpis(db, model, kpis)
                except KpiSnapshotInvalidError as exc:
                    raise HTTPException(
                        status_code=409,
                        detail=f"{KpiSnapshotInvalidError.error_code}: {exc}",
                    )
                # Snapshot pins the definition; live publication independently gates catalogue visibility.
                # Draft edits retain publication, while explicit undeploy hides the entry.
                kpis = [r.kpi for r in resolved if _kpi_published_for_consumption(r.kpi, model)]

        # Every deployed consumption surface needs the router's proof, including
        # a caller without a persona: composite operands can be outside its grants.
        persona = await resolve_effective_persona(
            db, current_user=current_user, model_id=model_id,
            requested_persona_id=persona_id,
        )
        # A draft rename must not hide a deployed definition. Keep the full
        # dependency graph below, and admit the pinned deployment before any
        # empty-candidate shortcut skips expensive binding probes.
        if exact_name is not None:
            kpis = [kpi for kpi in kpis if kpi.name == exact_name]

        publication_times: dict[str, datetime | None] = {}
        native_ids: set[UUID] = set()
        if (
            serving_only
            or persona
            or _kpi_transport_scope()
            or (_kpi_query_scope.get() or {}).get("_field_surface")
        ):
            model = served_model or await db.get(Model, model_id)
            if model is None:
                return []
            _admit_kpi_deployment(model, None)
            if exact_name is not None and not kpis:
                return []
            definitions, measures, served = await _kpi_visibility_rows(
                db, model, require_publication=serving_only, draft_preview=not serving_only,
            )
            try:
                policy_fingerprint = await _kpi_policy_fingerprint(
                    db, str(persona.id), current_user,
                ) if persona else ""
            except Exception as exc:
                log.warning("KPI list policy fingerprint withheld %s: %s", model_id, exc)
                return []
            # Each KPI still proves every evaluation node through the router;
            # the statements of all KPIs bind in one request.
            persona_key = str(persona.id) if persona else None
            proofs = [
                await _kpi_bind_proof(
                    definitions[kpi.id], db=db, model=model,
                    persona_id=persona_key, bearer=current_user.raw_token,
                    kpis_by_id=definitions, measures=measures, served_rows=served,
                    policy_fingerprint=policy_fingerprint, current_user=current_user,
                    cache_verdict=serving_only, draft_preview=not serving_only, bind_on_calendar_refusal=True,
                ) if kpi.id in definitions else _KpiBindProof(False, (), None)
                for kpi in kpis
            ]
            verdicts = await _settle_kpi_bind_proofs(
                proofs, model=model, persona_id=persona_key,
                bearer=current_user.raw_token, served_rows=served,
            )
            kpis = [kpi for kpi, allowed in zip(kpis, verdicts) if allowed]
            if serving_only:
                publication_times = _kpi_dependency_publication_times(definitions.values())
            if not is_privileged:
                native_ids = await _admitted_composite_value_refs(
                    kpis, model=model, persona_id=str(persona.id) if persona else None,
                    bearer=current_user.raw_token, measures=measures,
                )

        admitted_ids = {kpi.id for kpi in kpis}
        metadata = {}
        if serving_only and kpis and served_model is not None and served_model.deployed_version_id:
            metadata = await _deployed_kpi_catalogue_metadata(
                db, served_model, (kpi for kpi in definitions.values() if kpi.id in admitted_ids),
            )

        return [
            _kpi_catalogue_response(
                k, can_author=is_privileged,
                valid_after=publication_times.get(k.name),
                references=_KpiCatalogueReferences(
                    k.parent_kpi_id if k.parent_kpi_id in admitted_ids else None,
                    k.id in native_ids,
                    native_metadata=metadata.get(k.id),
                ),
            )
            for k in kpis
        ]
    return []


@internal_router.get("/projects/{project_id}/models/{model_id}/freshness", include_in_schema=False)
async def kpi_catalogue_freshness(
    project_id: UUID,
    model_id: UUID,
    persona_id: UUID | None = Query(default=None),
    caller_token: str | None = Header(default=None, alias="X-Tessallite-Caller-Token"),
    service_user: CurrentUser = Depends(require_service_scope(SCOPE_KPI_CATALOGUE_FRESHNESS)),
) -> dict:
    """Cheap live identity for a gateway Discover cache entry.

    This read owns publication and policy state; it does not make a visibility
    decision. A changed identity makes the gateway ask list_kpis again, where
    the deployed definition is bound over the caller's current persona surface.
    """
    refused = HTTPException(status_code=401, detail="Invalid caller token")
    if not caller_token:
        raise refused
    try:
        payload = decode_access_token(caller_token)
        current_user = _build_user_from_payload(payload)
    except Exception as exc:
        raise refused from exc
    if isinstance(current_user, CurrentServiceUser) or current_user.tenant_id != service_user.tenant_id:
        raise HTTPException(status_code=403, detail="Caller and service tenant must match")
    if isinstance(current_user, CurrentEmbedUser):
        await _validate_embed_session(current_user, refused)
    else:
        await _validate_regular_session(
            current_user, payload, refused, pat_resolver=resolve_pat_access, account_check=require_directory_account,
        )
    current_user.raw_token = caller_token
    async for db in get_tenant_db(service_user.tenant_id):
        model = await load_authorized_model(
            db, current_user, project_id=project_id, model_id=model_id,
        )
        persona = await resolve_effective_persona(
            db, current_user=current_user, model_id=model_id,
            requested_persona_id=persona_id,
        )
        project_slug = await db.scalar(
            select(Project.slug).where(Project.id == model.project_id)
        )
        if project_slug is None:
            raise HTTPException(status_code=404, detail="Project not found")
        return {
            "model_id": str(model.id),
            "model_slug": model.slug,
            "project_slug": project_slug,
            "status": model.status,
            "deployed_version_id": str(model.deployed_version_id) if model.deployed_version_id else None,
            "deploy_epoch": model.deploy_epoch,
            "security_epoch": model.security_epoch,
            # Source-side membership can change independently of any model edit.
            "member_cacheable": not await db.scalar(
                select(select(RowSecurityRule.id).where(
                    RowSecurityRule.model_id == model.id,
                    RowSecurityRule.is_enabled.is_(True),
                    RowSecurityRule.rule_type == "user_mapping",
                ).exists())
            ),
            "persona_id": str(persona.id) if persona else None,
            "persona_slug": persona.slug if persona else None,
            "kpi_fingerprint": await _kpi_catalogue_fingerprint(
                db, model, str(persona.id) if persona else None, current_user,
            ),
        }
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.get("/absolute-value-default-bands", response_model=list[dict])
async def get_absolute_value_default_bands(
    direction: Literal["higher_is_better", "lower_is_better", "closer_is_better"],
    target: Decimal | None = None,
    colorblind: bool = False,
) -> list[dict]:
    if target is not None and not target.is_finite():
        raise HTTPException(status_code=422, detail="The target must be a finite number")
    try:
        numeric_checked(target)
    except NumericError as exc:
        raise HTTPException(status_code=422, detail="The target is outside the supported numeric range") from exc
    bands = absolute_value_default_bands(direction, target, colorblind=colorblind)
    return [
        {"label": band.label, "color": band.color, "status": band.status,
         "min": serialize_kpi_number(band.min), "max": serialize_kpi_number(band.max)}
        for band in bands
    ]


def _kpi_read_response(kpi: KPI) -> KPIResponse:
    response = KPIResponse.model_validate(kpi)
    fields = {field: getattr(response, field) for field in (*KPI_TARGET_FIELDS, "business_definition")}
    normalize_saved_kpi_target(fields)
    if formula := canonical_guided_period_formula(response.expression, fields["business_definition"]):
        definition = fields["business_definition"]
        fields["expression"] = formula["expression"]
        fields["business_definition"] = {
            **definition, "_compiled": {**definition["_compiled"], **formula},
        }
    return response.model_copy(update=fields)


_CONSUMER_KPI_FIELDS = frozenset({
    "id", "model_id", "name", "display_name", "description", "display_folder",
    "kpi_type", "target_type", "target_value", "value_measure_id", "goal_measure_id",
    "presentation_type", "direction", "format_token", "format_custom", "unit_label",
    "null_display_value", "parent_kpi_id", "indicator_type",
    "certification_status", "is_deployed", "deployed_at", "evaluation_valid_after",
    "native_metadata", "created_at", "updated_at",
})


async def _deployed_kpi_measures(db, model: Model) -> dict[str, dict]:
    family = await deployed_family(
        db, model_id=model.id, family="kpis",
        expected_version_id=str(model.deployed_version_id),
    )
    return deployed_measure_metadata(family)


async def _deployed_kpi_catalogue_metadata(
    db, model: Model, definitions: Iterable[KPI], *, root: KPI | None = None,
) -> dict[UUID, KPINativeMetadata]:
    """Type the admitted inventory, or the graph already bound for detail."""
    kpis = {kpi.id: kpi for kpi in definitions}
    graph, _, _ = _build_kpi_evaluation_graph(kpis)
    if root is None:
        order = topological_sort(graph)[0]
    else:
        root_key = next(key for key, node in graph.items() if node.kpi_id == root.id)
        order = get_evaluation_order_for_kpi(root_key, graph)
    measures = await _deployed_kpi_measures(db, model)
    metadata: dict[UUID, KPINativeMetadata] = {}
    value_types: dict[str, NumericMemberType] = {}
    for name in order:
        kpi = kpis[graph[name].kpi_id]
        response = _kpi_read_response(kpi)
        native = deployed_kpi_native_metadata(
            response.model_dump(), measures,
            target_expression=_kpi_target_expression(kpi),
            use_bound_calendar=bool(response.business_definition and (
                response.time_dimension_id or time_window_dimension_id(response.business_definition)
            )),
            kpi_value_types=value_types,
        )
        metadata[kpi.id] = native
        value_types[name] = native.value_data_type
    return metadata


def _kpi_catalogue_response(
    kpi: KPI, *, can_author: bool, valid_after: datetime | None = None,
    references: _KpiCatalogueReferences,
) -> KPIResponse:
    response = _kpi_read_response(kpi)
    response.evaluation_valid_after = valid_after
    response.native_metadata = references.native_metadata or native_kpi_metadata(response.model_dump())
    if not can_author:
        response.parent_kpi_id = references.parent_id
        if response.kpi_type == "composite" and not references.composite_value_admitted:
            response.native_metadata.value_measure_name = None
        if response.goal_measure_id != response.native_metadata.goal_measure_id:
            response.goal_measure_id = None
    return authoring_response(
        response, can_author=can_author, consumer_fields=_CONSUMER_KPI_FIELDS,
    )


@router.get("/{kpi_id}", response_model=KPIResponse)
async def get_kpi(
    project_id: UUID,
    model_id: UUID,
    kpi_id: UUID,
    persona_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
    _: None = require_role("viewer"),
    query_scope: Annotated[None, Depends(_requested_kpi_scope)] = None,
) -> KPIResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        can_author = await caller_has_role(db, current_user, project_id, "modeler", model_id)
        kpi, references = await _load_visible_kpi_or_404(
            db, project_id=project_id, model_id=model_id, kpi_id=kpi_id,
            current_user=current_user, persona_id=persona_id,
            can_read_draft=can_author,
            include_catalogue_refs=True,
        )
        return _kpi_catalogue_response(kpi, can_author=can_author, references=references)
    raise HTTPException(status_code=500, detail="DB session exhausted")


async def _would_cycle(db, model_id: UUID, parent_id: UUID, child_id: UUID) -> bool:
    """Walk up the ancestor chain from parent_id; return True if child_id is found."""
    visited: set[UUID] = set()
    current = parent_id
    while current:
        if current == child_id:
            return True
        if current in visited:
            return True
        visited.add(current)
        node = await load_scoped_record(db, KPI, current, model_id=model_id)
        current = node.parent_kpi_id if node else None
    return False


# ---- Expression validation ----

async def _load_model_names(
    db, model_id: UUID,
) -> tuple[set[str], set[str], set[str]]:
    """Load measure, KPI, and dimension names for a model."""
    measure_rows = await db.execute(
        select(Measure.name).where(Measure.model_id == model_id)
    )
    measure_names = {row[0] for row in measure_rows}

    kpi_rows = await db.execute(
        select(KPI.name).where(KPI.model_id == model_id)
    )
    kpi_names = {row[0] for row in kpi_rows}

    dim_rows = await db.execute(
        select(Dimension.name).where(Dimension.model_id == model_id)
    )
    dim_names = {row[0] for row in dim_rows}

    return measure_names, kpi_names, dim_names


def _validation_result_to_response(result) -> KPIValidationResponse:
    """Convert a kpi_expression.ValidationResult to a Pydantic response."""
    return KPIValidationResponse(
        valid=result.valid,
        errors=[
            KPIValidationDiagnostic(
                code=e.code,
                message=e.message,
                position=e.position,
                suggestion=e.suggestion,
            )
            for e in result.errors
        ],
        warnings=[
            KPIValidationDiagnostic(
                code=w.code,
                message=w.message,
                position=w.position,
                suggestion=w.suggestion,
            )
            for w in result.warnings
        ],
        referenced_measures=result.referenced_measures,
        referenced_kpis=result.referenced_kpis,
        referenced_dimensions=result.referenced_dimensions,
        has_time_intelligence=result.has_time_intelligence,
        requires_time_dimension=result.requires_time_dimension,
        detected_agg_mode=result.detected_agg_mode,
        expression_tree=result.expression_tree,
    )


async def _validate_kpi_expression(
    db, model_id: UUID, expression: str | None, *, business_definition: dict | None = None,
) -> KPIValidationResponse | None:
    """Validate a KPI expression against the model. Returns None if no expression."""
    if not expression:
        return None
    measure_names, kpi_names, dim_names = await _load_model_names(db, model_id)
    result = validate_expression(
        expression,
        model_measures=measure_names,
        model_kpis=kpi_names,
        model_dimensions=dim_names,
    )
    validation = _validation_result_to_response(result)
    if validation.valid and business_definition:
        # Clearing an override reactivates the guided formula, so its
        # references must resolve even when absent from the executable value.
        references = _kpi_definition_references({"business_definition": business_definition})
        for name in sorted(references - kpi_names):
            validation.valid = False
            validation.errors.append(KPIValidationDiagnostic(
                code="UNKNOWN_KPI", message=f'KPI "{name}" not found in model.',
            ))
    return validation


async def _validate_kpi_value_expression(db, model_id: UUID, definition: dict) -> None:
    validation = await _validate_kpi_expression(
        db, model_id, definition.get("expression"), business_definition=definition.get("business_definition"),
    )
    if validation and not validation.valid:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Invalid KPI expression",
                "errors": [error.model_dump() for error in validation.errors],
            },
        )


async def _validate_kpi_target_expression(db, model_id: UUID, expression: str | None) -> None:
    if not expression:
        return
    validation = await _validate_kpi_expression(db, model_id, expression)
    if validation and not validation.valid:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Invalid target expression",
                "errors": [error.model_dump() for error in validation.errors],
            },
        )


async def _check_expression_cycles(
    db,
    model_id: UUID,
    kpi_name: str,
    expression: str | None,
    target_expression: str | None = None,
    parent_kpi_id: UUID | None = None,
    replace_parent: bool = False,
    kpi_id: UUID | None = None,
) -> list[str] | None:
    """Check if value or target expressions create a KPI dependency cycle.

    Returns a list of cycle path strings if cycles are found, or None.
    Composite ownership (parent_kpi_id) is included so that a child whose
    expression or target references its composite parent is detected as a
    cycle: parent -> child (ownership) -> parent (expression/target ref).
    A rename is checked on the graph the write produces: every ``kpi("old")``
    reference names the renamed KPI, as ``_rename_kpi_references`` rewrites
    them, and a reference the rewrite cannot reach refuses the rename.
    """
    if not expression and not target_expression and parent_kpi_id is None and kpi_id is None:
        return None

    # Load all KPIs for this model -- include parent_kpi_id so build_graph
    # can see composite ownership edges.
    result = await db.execute(
        select(
            KPI.id, KPI.name, KPI.expression,
            KPI.target_expression, KPI.parent_kpi_id, KPI.target_type,
        )
        .where(KPI.model_id == model_id)
    )
    kpis = [
        {
            "id": row[0],
            "name": row[1],
            "expression": row[2],
            "target_expression": saved_target_expression(row[5], row[3]),
            "parent_kpi_id": row[4],
        }
        for row in result
    ]

    # Replace the current KPI's definition (by id when updating/reverting so
    # renames keep composite children attached) or add it if new.
    found = False
    renamed_from: str | None = None
    for k in kpis:
        if (kpi_id is not None and k["id"] == kpi_id) or (kpi_id is None and k["name"] == kpi_name):
            if k["name"] != kpi_name:
                renamed_from = k["name"]
            k["name"] = kpi_name
            k["expression"] = expression
            k["target_expression"] = target_expression
            if parent_kpi_id is not None or replace_parent:
                k["parent_kpi_id"] = parent_kpi_id
            found = True
            break
    if not found:
        import uuid
        kpis.append({
            "id": kpi_id or uuid.uuid4(),
            "name": kpi_name,
            "expression": expression,
            "target_expression": target_expression,
            "parent_kpi_id": parent_kpi_id,
        })

    if renamed_from is not None:
        # The edited definition is included: once renamed, its own
        # kpi("old") can only mean itself, a self-reference.
        unreachable: set[str] = set()
        for k in kpis:
            try:
                for field in ("expression", "target_expression"):
                    k[field] = _renamed_kpi_expression(k[field], renamed_from, kpi_name)
            except ValueError:
                unreachable.add(k["name"])
        if unreachable:
            raise _kpi_rename_refusal(renamed_from, unreachable)

    dep_result = analyse_dependencies(kpis)
    if dep_result.cycles:
        return [c.message for c in dep_result.cycles]
    return None


async def _validate_prospective_kpi_dependencies(
    db, model_id: UUID, kpi: KPI, changes: dict, *, include_cycle_paths: bool = True,
) -> None:
    """Validate a normalized edit against the saved model definition graph.

    Without ``include_cycle_paths`` a refusal names no other KPI.
    """
    try:
        cycles = await _check_expression_cycles(
            db,
            model_id,
            changes.get("name", kpi.name),
            changes.get("expression", kpi.expression),
            saved_target_expression(
                changes.get("target_type", kpi.target_type),
                changes.get("target_expression", kpi.target_expression),
            ),
            parent_kpi_id=changes.get("parent_kpi_id", kpi.parent_kpi_id),
            replace_parent="parent_kpi_id" in changes,
            kpi_id=kpi.id,
        )
    except HTTPException as exc:
        if include_cycle_paths or exc.status_code != 409:
            raise
        raise _kpi_rename_refusal(kpi.name, set()) from None
    if cycles:
        detail = {"message": "KPI definition would create a dependency cycle"}
        if include_cycle_paths:
            detail["cycles"] = cycles
        raise HTTPException(status_code=400, detail=detail)


@router.post(
    "/validate-expression",
    response_model=KPIValidationResponse,
    dependencies=[require_role("modeler")],
)
async def validate_kpi_expression(
    model_id: UUID,
    body: KPIValidateExpressionRequest,
    current_user: CurrentUser = Depends(get_current_user),
) -> KPIValidationResponse:
    """Validate a KPI expression against the model without creating a KPI."""
    async for db in get_tenant_db(current_user.tenant_id):
        measure_names, kpi_names, dim_names = await _load_model_names(db, model_id)

        result = validate_expression(
            body.expression,
            model_measures=measure_names,
            model_kpis=kpi_names,
            model_dimensions=dim_names,
        )
        response = _validation_result_to_response(result)

        # Also validate target expression if provided
        if body.target_expression:
            target_result = validate_expression(
                body.target_expression,
                model_measures=measure_names,
                model_kpis=kpi_names,
                model_dimensions=dim_names,
            )
            if not target_result.valid:
                response.valid = False
                response.errors.extend([
                    KPIValidationDiagnostic(
                        code=f"TARGET_{e.code}",
                        message=f"Target expression: {e.message}",
                        position=e.position,
                        suggestion=e.suggestion,
                    )
                    for e in target_result.errors
                ])

        return response
    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---- CRUD ----

# _DEFINITION_FIELDS, _ALLOWED_CERTIFICATION_STATUSES,
# _enforce_kpi_create_certification_guard, _kpi_snapshot_dict,
# (Bug-7219); imported above. (_PRIVILEGED_CERTIFICATION_STATUSES is no longer
# imported here — its only kpis.py use, the PATCH cert-authority re-check, was
# removed as dead in the F-021-04 round-2 cleanup; it still lives in
# kpi_crud_helpers.py for the create-guard.)


async def _create_kpi_version(
    db, kpi: KPI, changed_by: str | None, summary: str | None,
) -> None:
    max_ver = await db.scalar(
        select(sa_func.max(KPIVersion.version_number))
        .where(KPIVersion.kpi_id == kpi.id)
    )
    snap = _kpi_snapshot_dict(kpi)
    db.add(KPIVersion(
        kpi_id=kpi.id,
        version_number=(max_ver or 0) + 1,
        changed_by=changed_by,
        change_summary=summary,
        snapshot=snap,
    ))


async def _dimension_data_types(db, dims: list[Dimension]) -> dict[str, str]:
    """Return source-column data types keyed by dimension id."""
    source_column_ids = {d.source_column_id for d in dims if d.source_column_id}
    if not source_column_ids:
        return {}

    result = await db.execute(
        select(ModelColumn).where(ModelColumn.id.in_(source_column_ids))
    )
    col_types = {c.id: (c.data_type or "").lower() for c in result.scalars().all()}
    return {str(d.id): col_types.get(d.source_column_id, "") for d in dims}


def _request_parameter_names() -> set[str]:
    """Map the existing app.<name> wire keys to declared parameter references."""
    return {"@" + key[4:].lower() for key in (_kpi_session_vars.get() or {})
            if key.lower().startswith("app.")}


async def _business_scope_for_evaluation(
    db, model, definition: dict, *, model_id: UUID | None = None, draft_preview: bool = False,
    parameter_overrides: bool = True,
    calendars: dict[str, tuple[str, int | None]] | None = None,
    bind_only: bool = False,
) -> dict | None:
    """Resolve supplied overrides in the router; preserve authored snapshot defaults."""
    filters = definition.get("filters") or []
    parameters = _request_parameter_names() if parameter_overrides else set()
    has_override = any(
        f.get("mode") == "parameter" and f.get("parameter_name", "").lower() in parameters
        for f in filters
    )
    if not has_override and not relative_filters_to_recompile(definition):
        return compiled_scope_for_evaluation(definition, calendars=calendars, bind_only=bind_only)

    metadata = None
    if model is not None and (has_override or not draft_preview):
        metadata = await resolve_served_filter_metadata(db, model)
    if metadata is None:
        result = await db.execute(select(Dimension).where(Dimension.model_id == (model_id or model.id)))
        dimensions = list(result.scalars().all())
        names = {str(d.id): d.name for d in dimensions}
        types = await _dimension_data_types(db, dimensions) if has_override else {}
    else:
        names, types = metadata

    scope = compiled_scope_for_evaluation(definition, names, calendars=calendars, bind_only=bind_only)
    if not has_override:
        return scope
    if scope is None:
        raise KpiSnapshotInvalidError("The parameterized KPI scope is missing.")

    from src.kpi_business_builder import _compile_filters

    predicates = _compile_filters(
        filters, names, None, types, strict=True, authored=True,
        parameter_placeholders=parameters, calendars=calendars, bind_only=bind_only,
    )
    runtime_scope = dict(scope)
    runtime_scope["filter_predicates"] = predicates
    runtime_scope["where_clause"] = " AND ".join(
        predicates + (scope.get("time_window_predicates") or [])
    ) or None
    return runtime_scope


async def _validate_and_compile_business_definition(
    db, model_id: UUID, data: dict, *, saved_value: dict | None = None,
) -> None:
    """Validate and compile business_definition, merging results into *data*.

    If ``business_definition`` is present, this function validates it against
    the model's measures/dimensions/parameters, compiles it to a KPI
    expression + filter/time-window predicates, and populates the legacy
    fields (``expression``, ``kpi_type``, ``time_dimension_id``, etc.) so
    that the existing evaluation pipeline works without changes.
    """
    from src.kpi_business_builder import (
        compile_business_definition,
        validate_business_definition,
    )

    bd = data.get("business_definition")
    if not bd or not isinstance(bd, dict):
        return
    bd = dict(bd)

    measures_result = await db.execute(
        select(Measure).where(Measure.model_id == model_id)
    )
    measures = list(measures_result.scalars().all())
    measure_ids = {str(m.id) for m in measures}
    measure_name_map = {str(m.id): m.name for m in measures}

    dims_result = await db.execute(
        select(Dimension).where(Dimension.model_id == model_id)
    )
    dims = list(dims_result.scalars().all())
    dimension_ids = {str(d.id) for d in dims}
    dimension_name_map = {str(d.id): d.name for d in dims}
    dimension_data_types = await _dimension_data_types(db, dims)
    time_dimension_ids = {str(d.id) for d in dims if _is_time_dimension(d)}
    time_dim_name_map = {str(d.id): d.name for d in dims if str(d.id) in time_dimension_ids}

    params_result = await db.execute(
        select(ModelParameter).where(ModelParameter.model_id == model_id)
    )
    param_names = {p.name for p in params_result.scalars().all()}

    window_dimension_id = time_window_dimension_id(bd)
    date_filter_ids = relative_filter_dimension_ids(bd)
    if window_dimension_id:
        date_filter_ids.add(window_dimension_id)
    if date_filter_ids - time_dimension_ids:
        raise HTTPException(status_code=400, detail=_GUIDED_DATE_DIMENSION_REQUIRED)

    errors = validate_business_definition(
        bd, measure_ids, dimension_ids, time_dimension_ids, param_names,
    )
    if errors:
        raise HTTPException(
            status_code=400,
            detail={"message": "Invalid business definition", "errors": errors},
        )

    dimension_id = _validate_calculation_time_dimension(bd, data.get("time_dimension_id"))
    if dimension_id is not None:
        if str(dimension_id) not in time_dimension_ids:
            raise HTTPException(status_code=400, detail=_GUIDED_DATE_DIMENSION_REQUIRED)
        data["time_dimension_id"] = dimension_id

    compiled = compile_business_definition(
        bd, measure_name_map, dimension_name_map, time_dim_name_map,
        dimension_data_types=dimension_data_types,
    )

    data["expression"] = _guided_value_expression(data, compiled.expression, saved_value)
    if compiled.kpi_type and not data.get("kpi_type"):
        data["kpi_type"] = compiled.kpi_type
    if compiled.direction:
        data.setdefault("direction", compiled.direction)
    data["target_type"] = compiled.target_type
    data["target_value"] = compiled.target_value
    data["target_expression"] = compiled.target_expression
    data["target_period"] = compiled.target_period

    bd["_compiled"] = {
        "expression": compiled.expression,
        "filter_predicates": compiled.filter_predicates,
        "time_window_predicates": compiled.time_window_predicates,
        "where_clause": compiled.where_clause,
        "summary": compiled.summary,
        "summary_tokens": compiled.summary_tokens,
        "base_expression": compiled.base_expression,
        "ti_type": compiled.ti_type,
        "ti_grain": compiled.ti_grain,
        "ti_n_periods": compiled.ti_n_periods,
        "time_window_start_sql": compiled.time_window_start_sql,
        "time_window_end_sql": compiled.time_window_end_sql,
        "time_window_end_inclusive": compiled.time_window_end_inclusive,
        "share_type": compiled.share_type,
        "share_dimension": compiled.share_dimension,
        "share_n": compiled.share_n,
    }
    target = bd.get("target") or {}
    if compiled.target_type == "measure" and not target.get("expression"):
        bd["_compiled"]["target_expression"] = compiled.target_expression
    data["business_definition"] = bd


_KPI_PREVIEW_SETTINGS = {
    "calc_agg_mode", "inner_agg", "inner_grain", "outer_agg",
    "at_grain", "non_additive_agg", "carry_forward",
    "direction", "presentation_meta", "trend_period", "trend_threshold", "trend_sparkline_periods",
    "format_token", "format_custom", "unit_label", "null_display_value",
}


def _guided_value_expression(data: dict, compiled: str, saved: dict | None) -> str:
    expression = data.get("expression")
    if saved is None:
        return expression or compiled
    saved_expression = saved.get("expression")
    formula_changed = data["business_definition"].get("formula") != saved["business_definition"].get("formula")
    if "expression" in data and expression != saved_expression and (
        not formula_changed or not same_kpi_expression(expression, saved_expression)
    ):
        return expression or compiled
    if formula_changed:
        return compiled
    saved_compiled = (saved["business_definition"].get("_compiled") or {}).get("expression")
    if not saved_expression or same_kpi_expression(saved_expression, saved_compiled):
        return compiled
    if not saved_compiled and not same_kpi_expression(saved_expression, compiled):
        raise HTTPException(
            status_code=409,
            detail="The saved KPI value expression cannot be verified. Specify its formula again.",
        )
    return saved_expression


async def _legacy_target_expression_was_edited(
    db, kpi_id: UUID, saved: dict, version_number: int | None,
) -> bool:
    """Find the scalar-only edit that actually changed the saved expression."""
    query = (
        select(KPIVersion.version_number, KPIVersion.snapshot, KPIVersion.change_summary)
        .where(KPIVersion.kpi_id == kpi_id)
        .order_by(KPIVersion.version_number.desc())
    )
    if version_number is not None:
        query = query.where(KPIVersion.version_number <= version_number)
    context_fields = ("business_definition", *(field for field in KPI_TARGET_FIELDS if field != "target_expression"))
    expression = saved["target_expression"]
    later_number = None
    later_summary = None
    versions = await db.stream(query)
    try:
        async for number, snapshot, summary in versions:
            if later_number is None and version_number is not None and number != version_number:
                break
            if later_number is not None and number != later_number - 1:
                break
            if any(snapshot.get(field) != saved.get(field) for field in context_fields):
                break
            if snapshot.get("target_expression") != expression:
                return (
                    "target_expression" in snapshot
                    and later_summary is not None
                    and "target_expression" in later_summary
                    and "business_definition" not in later_summary
                )
            later_number = number
            later_summary = (
                summary.removeprefix("Updated: ").split(", ")
                if summary and summary.startswith("Updated: ") else None
            )
    finally:
        await versions.close()
    return False


def _saved_target_measure_id(saved: dict) -> str | None:
    target = (saved["business_definition"] or {}).get("target") or {}
    return saved.get("target_measure_id") or (
        target.get("measure_id") if target.get("type") == "measure" else None
    )


async def _saved_business_target(
    db, model_id: UUID, kpi_id: UUID, saved: dict, *, version_number: int | None = None,
) -> dict | None:
    """Recover the effective guided target from its saved definition and scalar fields."""
    definition = saved["business_definition"]
    if not definition:
        return definition
    fields = {field: saved[field] for field in KPI_TARGET_FIELDS if field in saved}
    target = definition.get("target") or {}
    if fields.get("target_type", target.get("type")) == "measure":
        # A null scalar ID in a snapshot can mean the ID was embedded only.
        if not fields.get("target_measure_id"):
            fields.pop("target_measure_id", None)
        measure_id = _saved_target_measure_id(saved)
        expression = fields.get("target_expression")
        if measure_id and expression and expression != target.get("expression"):
            generated_expression = None
            if not target.get("measure_id") or target["measure_id"] == measure_id:
                generated_expression = (definition.get("_compiled") or {}).get("target_expression")
            if expression == generated_expression:
                fields["target_expression"] = None
            elif generated_expression is None:
                # Before target provenance was saved, compiler output for an ID
                # was always a single measure call in this exact spelling.
                match = re.fullmatch(r'measure\("([^"]*)"\)', expression)
                if match and not await _legacy_target_expression_was_edited(db, kpi_id, saved, version_number):
                    measure = await load_scoped_record(db, Measure, UUID(str(measure_id)), model_id=model_id)
                    if measure is None or match[1] == measure.name:
                        # Compilation reports an ID that no longer belongs to the model.
                        fields["target_expression"] = None
                    else:
                        raise HTTPException(
                            status_code=409,
                            detail="The saved KPI target expression cannot be verified. Specify the target again.",
                        )
    return sync_business_target(definition, fields)


async def _canvas_kpi_definition(db, kpi: KPI) -> dict | None:
    """Capture authored replay input when the locked definition can be verified."""
    saved = _kpi_snapshot_dict(kpi)
    try:
        definition = await _saved_business_target(db, kpi.model_id, kpi.id, saved)
        if definition:
            # Verify the date and filter references before offering Undo.
            # Without compiler provenance, restoration also has to establish
            # whether the saved expression was generated by the guided formula.
            check = {"business_definition": definition, "time_dimension_id": saved["time_dimension_id"]}
            await _validate_and_compile_business_definition(db, kpi.model_id, check, saved_value=saved)
    except HTTPException as exc:
        if exc.status_code in (400, 409):
            return None
        raise
    if definition:
        compiled = definition.get("_compiled") or {}
        saved["business_definition"] = {key: value for key, value in definition.items() if key != "_compiled"}
        if generated_expression := compiled.get("expression"):
            is_generated = saved["expression"] == generated_expression
        else:
            is_generated = same_kpi_expression(saved["expression"], check["business_definition"]["_compiled"]["expression"])
        if is_generated:
            saved["expression"] = None
        scalar_measure_id = saved["target_measure_id"]
        for field in KPI_TARGET_FIELDS:
            saved.pop(field)
        # PATCH must explicitly reset a generated measure expression even if
        # the current KPI uses an authored expression on the same measure.
        target = definition.get("target") or {}
        saved["target_type"] = target.get("type")
        if target.get("type") == "measure" and scalar_measure_id:
            saved["target_measure_id"] = scalar_measure_id
        saved["target_expression"] = target.get("expression")
    return saved


def _echoes_saved_business_target(definition: dict, updates: dict, saved: dict) -> bool:
    if not saved["business_definition"]:
        return False
    old_target = saved["business_definition"].get("target")
    target = definition.get("target")
    edited_fields = updates.keys() & KPI_TARGET_FIELDS
    if not edited_fields and target == old_target:
        return True
    if (
        target == old_target and saved["target_type"] == "prior_period"
        and updates.get("target_type", "prior_period") == "prior_period"
        and edited_fields <= {"target_type", "target_period"}
    ):
        return True
    # A filter edit or Business Builder save can echo the measure ID without
    # echoing the reconciled expression. An explicit expression edit takes precedence.
    if "target_expression" not in edited_fields and saved["target_type"] == "measure":
        measure_id = _saved_target_measure_id(saved)
        return bool(
            measure_id and isinstance(target, dict)
            and target.get("type") == updates.get("target_type", "measure") == "measure"
            and not target.get("expression")
            and target.get("measure_id") == measure_id == str(updates.get("target_measure_id", measure_id))
        )
    return False


async def _reconcile_measure_target_expression(
    db, model_id: UUID, kpi_id: UUID, updates: dict, saved: dict,
) -> dict | None:
    """Keep generated expressions bound to their measure and recover saved provenance."""
    definition = updates.get("business_definition")
    target = (definition.get("target") or {}) if definition else {}
    if not isinstance(target, dict):
        return None
    kind = updates.get("target_type", target.get("type") if definition else saved["target_type"])
    if kind != "measure":
        return None

    scalar_id = updates.get("target_measure_id")
    embedded_id = target.get("measure_id")
    if scalar_id and embedded_id and str(scalar_id) != str(embedded_id):
        raise HTTPException(status_code=409, detail="Specify the same measure ID in both KPI target fields.")

    saved_id = _saved_target_measure_id(saved)
    measure_id = scalar_id or (embedded_id if definition else saved_id)
    expression = updates.get("target_expression")
    replacement_detail = "Specify the target by measure ID, or set the expression explicitly in the guided target."
    old_target = (saved["business_definition"] or {}).get("target") or {}
    if (
        not expression and saved["target_type"] == "measure" and saved_id
        and target.get("type") == old_target.get("type") == "measure"
        and embedded_id and str(embedded_id) != saved_id
        and embedded_id == old_target.get("measure_id")
        and target.get("expression") == old_target.get("expression")
    ):
        if scalar_id:
            raise HTTPException(status_code=409, detail=replacement_detail)
        # A replay without a scalar expression still carries the stale guided ID.
        saved_definition = await _saved_business_target(db, model_id, kpi_id, saved)
        updates["target_measure_id"] = UUID(saved_id)
        updates["target_expression"] = saved_definition["target"].get("expression")
        return saved_definition
    if not expression or not measure_id or target.get("expression") == expression:
        return None

    saved_definition = None
    if saved["business_definition"] and saved_id and expression == saved.get("target_expression"):
        saved_definition = await _saved_business_target(db, model_id, kpi_id, saved)
        if str(measure_id) != saved_id:
            if scalar_id or embedded_id != old_target.get("measure_id"):
                raise HTTPException(status_code=409, detail=replacement_detail)
            # A legacy scalar-only edit can leave the old ID in the guided
            # definition. Replaying that definition keeps the effective ID.
            updates["target_measure_id"] = UUID(saved_id)
            scalar_id = updates["target_measure_id"]
        if ((saved_definition or {}).get("target") or {}).get("expression") == expression:
            return None
    else:
        name = single_kpi_measure_name(expression)
        if name is None:
            return None
        try:
            measure = await load_scoped_record(db, Measure, UUID(str(measure_id)), model_id=model_id)
        except ValueError:
            measure = None  # The guided validator reports the invalid ID.
        if measure is not None and name != measure.name:
            raise HTTPException(status_code=409, detail=replacement_detail)

    # An older client may echo a null scalar ID alongside the guided ID.
    # Compile via the ID even if it has since become unavailable.
    updates.pop("target_expression")
    if scalar_id is None:
        updates.pop("target_measure_id", None)
    return saved_definition


async def _reconcile_guided_kpi_edit(db, model_id: UUID, updates: dict, kpi: KPI) -> dict | None:
    """Apply saved provenance to the prospective guided definition before compilation."""
    saved = _kpi_snapshot_dict(kpi)
    definition = updates.get("business_definition")
    saved_definition = await _reconcile_measure_target_expression(db, model_id, kpi.id, updates, saved)
    if definition:
        if _echoes_saved_business_target(definition, updates, saved):
            saved_definition = saved_definition or await _saved_business_target(db, model_id, kpi.id, saved)
            definition = dict(definition)
            definition.pop("target", None)
            if "target" in saved_definition:
                definition["target"] = saved_definition["target"]
            updates.setdefault("target_measure_id", kpi.target_measure_id)
            if saved["target_type"] == "prior_period" and "target_period" in updates:
                definition = sync_business_target(definition, updates, editing=True)
        else:
            definition = sync_business_target(definition, updates, editing=True)
    else:
        same_type = updates.get("target_type", kpi.target_type) == kpi.target_type
        measure_id = _saved_target_measure_id(saved)
        same_measure = (
            "target_measure_id" not in updates
            or str(updates["target_measure_id"] or "") == (measure_id or "")
        )
        replaces_measure = updates.get("target_measure_id") and not same_measure
        if not same_type or replaces_measure or "target_expression" in updates:
            saved.pop("target_expression", None)
        definition = saved_definition or await _saved_business_target(db, model_id, kpi.id, saved)
        definition = sync_business_target(definition, updates, editing=True)
        updates.setdefault("target_measure_id", kpi.target_measure_id if same_type else None)

    # A replacement window supplies its own date. Without a window, retain
    # the separately configured calculation date unless the caller edits it.
    if not updates.get("business_definition") or not time_window_dimension_id(definition):
        updates.setdefault("time_dimension_id", kpi.time_dimension_id)

    updates["business_definition"] = definition
    return saved if kpi.business_definition else None


def _validate_presentation_bands(meta: dict | None) -> None:
    if meta is None or "bands" not in meta:
        return
    band_errors = validate_bands(meta["bands"])
    if band_errors:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Invalid threshold band configuration",
                "errors": band_errors,
            },
        )


def _resolve_kpi_evaluation_settings(
    kpi: KPI, changes: dict, *, legacy_preview: dict | None = None,
) -> dict:
    """Resolve the settings that a partial update will evaluate with."""
    updates = dict(legacy_preview or {})
    definition = changes.get("business_definition")
    if definition and "direction" in definition:
        updates["direction"] = business_definition_direction(definition)
    updates.update(changes)
    settings = {field: updates.get(field, getattr(kpi, field)) for field in _KPI_PREVIEW_SETTINGS}
    _validate_presentation_bands(updates.get("presentation_meta"))
    if (meta := settings["presentation_meta"]) is not None:
        settings["presentation_meta"] = dict(meta)
        _coerce_closer_absolute(settings)
    return settings


def _refuse_incompatible_kpi_target(fields: dict, *, prefix: str = "") -> None:
    authored = {field: fields.get(field) for field in KPI_TARGET_FIELDS}
    normalized = dict(authored)
    normalize_kpi_target(normalized)
    incompatible = [
        f"{prefix}{field.removeprefix('target_')}" if prefix else field
        for field in KPI_TARGET_FIELDS[1:]
        if authored[field] is not None and normalized[field] is None
    ]
    if incompatible:
        raise HTTPException(
            status_code=400,
            detail=f"Incompatible fields for this KPI target type: {', '.join(incompatible)}",
        )


def _same_authored_target_field(field: str, nested, scalar) -> bool:
    if scalar is None:
        return False
    try:
        if field == "target_value":
            return Decimal(str(nested)) == scalar
        if field == "target_measure_id":
            return UUID(str(nested)) == scalar
        if field == "target_expression":
            return isinstance(nested, str) and same_kpi_expression(nested, scalar)
    except (InvalidOperation, ValueError):
        return False
    return nested == scalar


class CompositionRecovery(BaseModel):
    child_ids: list[UUID] = Field(min_length=1)
    signature: str = Field(pattern=r"^[0-9a-f]{64}$")


class CanvasKPICreate(KPICreate):
    composition_recovery: CompositionRecovery | None = None


def _composition_signature(tenant: str, model_id: UUID, name: str, children: list[KPI]) -> str:
    """Authenticate the complete membership and the detached children's state."""
    members = []
    for child in sorted(children, key=lambda row: row.id):
        snapshot = _kpi_snapshot_dict(child)
        snapshot.pop("parent_kpi_id")
        members.append((str(child.id), child.updated_at.isoformat(), snapshot))
    payload = json.dumps([tenant, str(model_id), name, members], sort_keys=True).encode()
    return hmac.digest(_settings.JWT_SECRET_KEY.encode(), b"kpi-composition:" + payload, "sha256").hex()


async def _recover_composition(db, parent: KPI, recovery: CompositionRecovery, user: CurrentUser) -> None:
    children = list((await db.scalars(select(KPI).where(
        KPI.model_id == parent.model_id, KPI.id.in_(recovery.child_ids),
    ).with_for_update())).all())
    if (len(children) != len(recovery.child_ids)
            or any(child.parent_kpi_id is not None for child in children)
            or not hmac.compare_digest(
                recovery.signature, _composition_signature(user.tenant_id, parent.model_id, parent.name, children),
            )):
        raise HTTPException(status_code=409, detail="The deleted KPI's composition has changed.")
    for child in children:
        child.parent_kpi_id = parent.id
        if child.certification_status in ("shared", "certified"):
            child.certification_status = "draft"
    await db.flush()
    await _validate_prospective_kpi_dependencies(db, parent.model_id, parent, {})
    for child in children:
        await _create_kpi_version(db, child, user.email, "Restored parent KPI")
        await audit_required(
            db, action="kpi.update", severity="info", actor_email=user.email,
            target_type="kpi", target_id=child.id, target_name=child.display_name or child.name,
            detail={"parent_kpi_id": str(parent.id)},
        )


@router.post(
    "",
    response_model=KPIResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_kpi(
    project_id: UUID,
    model_id: UUID,
    body: CanvasKPICreate,
    current_user: CurrentUser = Depends(get_current_user),
) -> KPIResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        # Bug-7982: serialise KPI definition/governance writes against Save/revert.
        await acquire_model_definition_lock(db, model_id)
        data = body.model_dump()
        recovery = data.pop("composition_recovery", None)
        if recovery and await db.scalar(select(KPI.id).where(
            KPI.model_id == model_id, KPI.name == body.name,
        )):
            raise HTTPException(status_code=409, detail="The KPI name is already in use.")

        # Bug-6264: certification is admin-only governance, applied through the
        # dedicated /certify endpoint — never minted at birth by a modeler. A KPI
        # is always created in a non-privileged state (mirrors NamedSetCreate,
        # which omits the field entirely). KPICreate exposes certification_status
        # (Bug-6893) so clients can specify "draft", but the guard below ensures
        # a non-admin cannot mint a born-shared/certified KPI.
        # Bug-9443 (Option A): authority is the caller's EFFECTIVE project/model
        # admin binding (via caller_has_role), not the coarse token role.
        await _enforce_kpi_create_certification_guard(
            data, current_user, db=db, project_id=project_id, model_id=model_id,
        )

        # Bug-6893: when certification_status was not sent by the client, the
        # schema default (None) would override the ORM column default ("draft")
        # because SQLAlchemy treats explicit None differently from absent keys.
        # Strip it so the DB default applies.
        if data.get("certification_status") is None:
            data.pop("certification_status", None)

        # A dimension FK may point to a different model in the tenant. Validate
        # the submitted ID under the definition lock before compiling the
        # guided definition, which can inherit the validated window field.
        await ensure_ref_in_model(
            db,
            Dimension,
            ref_id=data.get("time_dimension_id"),
            model_id=model_id,
            project_id=project_id,
            field_name="time_dimension_id",
            noun="a dimension",
        )

        # Check authored scalar fields before guided compilation can discard
        # them. An omitted guided target type comes from the definition.
        definition = data.get("business_definition")
        target = (definition or {}).get("target")
        authored_target = {field: data[field] for field in KPI_TARGET_FIELDS}
        if isinstance(target, dict) and "target_type" not in body.model_fields_set:
            authored_target["target_type"] = target.get("type")
        _refuse_incompatible_kpi_target(authored_target)
        if isinstance(target, dict):
            nested = {field: target.get(field.removeprefix("target_")) for field in KPI_TARGET_FIELDS}
            effective_kind = authored_target["target_type"]
            _refuse_incompatible_kpi_target(
                {**nested, "target_type": effective_kind},
                prefix="business_definition.target.",
            )
            if "type" in target and (nested["target_type"] or "none") != (effective_kind or "none"):
                raise HTTPException(
                    status_code=400,
                    detail="business_definition.target.type conflicts with target_type",
                )
            for field in KPI_TARGET_FIELDS[1:]:
                if (
                    nested[field] is not None and field in body.model_fields_set
                    and not _same_authored_target_field(field, nested[field], authored_target[field])
                ):
                    nested_field = field.removeprefix("target_")
                    raise HTTPException(
                        status_code=400,
                        detail=f"business_definition.target.{nested_field} conflicts with {field}",
                    )

        # A guided create inherits omitted target fields from the definition.
        if definition:
            for field in KPI_TARGET_FIELDS:
                if field not in body.model_fields_set:
                    data.pop(field)
            data["business_definition"] = sync_business_target(data["business_definition"], data)
        await _validate_and_compile_business_definition(db, model_id, data)
        normalize_kpi_target(data)

        # Validate parent_kpi_id (Bug-8945: migrated to canonical _scope primitive)
        if data.get("parent_kpi_id"):
            await ensure_ref_in_model(
                db,
                KPI,
                ref_id=data["parent_kpi_id"],
                model_id=model_id,
                project_id=project_id,
                field_name="parent_kpi_id",
                noun="a KPI in this model",
            )

        await _validate_kpi_value_expression(db, model_id, data)

        await _validate_kpi_target_expression(db, model_id, data.get("target_expression"))
        _validate_prior_period_target(data)

        # Validate the complete prospective graph. Expression and ownership
        # edges are only safe when considered together, including target-only
        # KPIs whose value expression is intentionally absent.
        if data.get("expression") or data.get("target_expression"):
            create_parent_id = data.get("parent_kpi_id")
            if isinstance(create_parent_id, str):
                create_parent_id = UUID(create_parent_id)
            cycles = await _check_expression_cycles(
                db,
                model_id,
                data["name"],
                data.get("expression"),
                data.get("target_expression"),
                parent_kpi_id=create_parent_id,
            )
            if cycles:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "message": "KPI definition would create a dependency cycle",
                        "cycles": cycles,
                    },
                )

        # Validate target_measure_id (Bug-8945: migrated to canonical _scope primitive)
        if data.get("target_measure_id"):
            await ensure_ref_in_model(
                db,
                Measure,
                ref_id=data["target_measure_id"],
                model_id=model_id,
                project_id=project_id,
                field_name="target_measure_id",
                noun="a measure in this model",
            )

        _validate_presentation_bands(data.get("presentation_meta"))

        _coerce_closer_absolute(data)

        kpi = KPI(model_id=model_id, created_by=current_user.email, **data)
        db.add(kpi)
        await db.flush()
        if recovery:
            await _recover_composition(db, kpi, body.composition_recovery, current_user)
        await _create_kpi_version(db, kpi, current_user.email, "Created")
        await audit_required(
            db, action="kpi.create", severity="info",
            actor_email=current_user.email,
            target_type="kpi", target_id=kpi.id,
            target_name=kpi.display_name or kpi.name,
            detail={"expression": kpi.expression, "model_id": str(model_id)},
        )
        await db.commit()
        await db.refresh(kpi)

        # A new child under a composite parent changes the parent's score.
        # Evict the parent and its transitive consumers so a stale cached
        # composite score is never served after a child is added.
        await _invalidate_kpi_and_dependents(
            db, model_id, kpi.id, kpi.name,
        )

        return _kpi_read_response(kpi)
    raise HTTPException(status_code=500, detail="DB session exhausted")


class KPIUpdateResponse(KPIResponse):
    canvas_history: dict[str, dict] | None = None
    # False when the save left every stored value as it was: nothing was
    # written, so editors record no edit and no undo step.
    content_changed: bool


@router.patch(
    "/{kpi_id}",
    response_model=KPIUpdateResponse,
    response_model_exclude_unset=True,
    dependencies=[require_role("modeler")],
)
async def update_kpi(
    project_id: UUID,
    model_id: UUID,
    kpi_id: UUID,
    body: KPIUpdate,
    current_user: CurrentUser = Depends(get_current_user),
    capture_history: Annotated[bool, Query()] = False,
    replay_history: Annotated[bool, Query()] = False,
) -> KPIResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (read-modify-write: entity read UNDER lock)
        # Bug-7982: serialise KPI definition/governance writes against Save/revert.
        kpi = await load_scoped_record(db, KPI, kpi_id, model_id=model_id)
        if kpi is None:
            raise HTTPException(status_code=404, detail="KPI not found")
        updates = body.model_dump(exclude_unset=True)

        # Validate an explicit field edit before applying it. A null
        # calculation field still inherits the guided window's date field.
        if "time_dimension_id" in updates:
            await _validate_kpi_edit_time_dimension_ref(db, project_id, model_id, updates["time_dimension_id"])

        settings = _resolve_kpi_evaluation_settings(kpi, updates)
        replaces_definition = bool(updates.get("business_definition"))
        if not replaces_definition:
            if "business_definition" not in updates and "time_dimension_id" in updates:
                dimension_id = _validate_calculation_time_dimension(
                    kpi.business_definition, updates["time_dimension_id"],
                )
                if kpi.business_definition and dimension_id and not await _resolve_time_column(db, dimension_id, model_id):
                    raise HTTPException(status_code=400, detail=_GUIDED_DATE_DIMENSION_REQUIRED)
                updates["time_dimension_id"] = dimension_id
        if "business_definition" in updates or updates.keys() & {*KPI_TARGET_FIELDS, "expression"}:
            if updates.get("business_definition", kpi.business_definition):
                definition_patch = dict(updates)
                if replaces_definition:
                    definition_patch["direction"] = settings["direction"]
                if replay_history and replaces_definition:
                    # History carries explicit authored input. Comparing it
                    # to the current row would mistake an equal expression
                    # for an editor echo when the guided formula changed.
                    definition_patch["business_definition"] = sync_business_target(
                        definition_patch["business_definition"], definition_patch,
                    )
                    saved = None
                else:
                    saved = await _reconcile_guided_kpi_edit(db, model_id, definition_patch, kpi)
                await _validate_and_compile_business_definition(db, model_id, definition_patch, saved_value=saved)
                normalize_kpi_target(definition_patch, replaces_business_definition=True)
                if replaces_definition:
                    updates = definition_patch
                else:
                    updates.update({field: definition_patch[field] for field in (*KPI_TARGET_FIELDS, "business_definition")})
                    if "expression" in updates or definition_patch["expression"] != kpi.expression:
                        updates["expression"] = definition_patch["expression"]
            else:
                normalize_kpi_target_update(
                    {field: getattr(kpi, field) for field in KPI_TARGET_FIELDS},
                    updates,
                )

        if updates.get("target_measure_id"):
            await ensure_ref_in_model(
                db,
                Measure,
                ref_id=updates["target_measure_id"],
                model_id=model_id,
                project_id=project_id,
                field_name="target_measure_id",
                noun="a measure in this model",
            )

        # Validate parent_kpi_id (Bug-8945: migrated to canonical _scope primitive)
        if updates.get("parent_kpi_id"):
            await ensure_ref_in_model(
                db,
                KPI,
                ref_id=updates["parent_kpi_id"],
                model_id=model_id,
                project_id=project_id,
                field_name="parent_kpi_id",
                noun="a KPI in this model",
            )
            if await _would_cycle(db, model_id, updates["parent_kpi_id"], kpi_id):
                raise HTTPException(
                    status_code=400,
                    detail="parent_kpi_id would create a cycle",
                )

        await _validate_kpi_value_expression(db, model_id, updates)

        await _validate_kpi_target_expression(db, model_id, updates.get("target_expression"))
        _validate_prior_period_target(updates, current=kpi)

        # Validate the merged definition for every dependency-graph mutation.
        # The ancestry-only _would_cycle check cannot see a stored kpi() edge
        # when parent_kpi_id changes by itself.
        if any(
            field in updates
            for field in ("name", "expression", "target_expression", "parent_kpi_id")
        ):
            await _validate_prospective_kpi_dependencies(db, model_id, kpi, updates)

        if "presentation_meta" in updates or settings["presentation_meta"] != kpi.presentation_meta:
            updates["presentation_meta"] = settings["presentation_meta"]

        # Certification guard.
        # Bug-9402 / Wave C decision #8: the write authority for a privileged
        # certification status is the caller's EFFECTIVE project/model binding
        # (modeler+), NOT the coarse token role. A coarse "admin" token with a
        # restrictive binding cannot mint certified/shared/deprecated; a modeler
        # binding can. Human tenant/system admins keep their bypass through the
        # shared helper. Uses the same effective-binding helper as draft READ
        # (F-017-12), so the two entitlement decisions can no longer disagree.
        # The binding lookup is only performed when a privileged status
        # transition is actually requested (short-circuit) — a plain field edit
        # never issues the extra query.
        prev_cert_status = kpi.certification_status
        if "certification_status" in updates:
            requested = updates["certification_status"]
            # Bug-6264: reject arbitrary strings AND an explicit null —
            # certification_status is a NOT NULL controlled enum, not free text.
            # Skipping null here would fail open (bypass the privileged-status
            # gate) and hit a NOT NULL 500 on commit; fail closed with 422.
            if requested not in _ALLOWED_CERTIFICATION_STATUSES:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "certification_status must be one of: "
                        + ", ".join(_ALLOWED_CERTIFICATION_STATUSES)
                    ),
                )
            # Authority to set a privileged ("certified"/"shared"/"deprecated")
            # status via PATCH is modeler+ only (Wave C decision #8), enforced at
            # the route dependency ``require_role("modeler")`` — which checks the
            # caller's EFFECTIVE binding, not the coarse token role, and lets a
            # human tenant/system admin bypass. The former inner
            # ``not caller_has_role("modeler")`` re-check was dead: any caller
            # reaching this body already holds modeler+ (or is a human admin), so
            # the check could never deny. Removed in the F-021-04 hard-cutover
            # round-2 cleanup (F1); the enum guard above stays (fail-closed 422).

        was_certified = kpi.certification_status in ("certified", "shared")

        # Capture old name before mutation for dependent cache invalidation
        old_kpi_name = kpi.name
        old_parent_kpi_id = kpi.parent_kpi_id
        history_fields = set(updates.keys() & _DEFINITION_FIELDS)
        if "certification_status" in updates:
            history_fields.add("certification_status")
        if "business_definition" in history_fields:
            history_fields.update(("expression", "time_dimension_id", *KPI_TARGET_FIELDS))
        before = await _canvas_kpi_definition(db, kpi) if capture_history else None

        # An editor resends the whole definition on every save. Demotion,
        # versioning and audit follow the values that change, compared in the
        # version snapshot's own serialisation (as revert does), never the
        # presence of a field in the request.
        stored = _kpi_snapshot_dict(kpi)
        stored_other = {k: getattr(kpi, k) for k in updates if k not in stored}
        for k, v in updates.items():
            setattr(kpi, k, v)
        written = _kpi_snapshot_dict(kpi)
        changed_fields = {k for k in stored if stored[k] != written[k]}
        changed_fields.update(k for k, v in stored_other.items() if getattr(kpi, k) != v)
        changed_keys = sorted(changed_fields & _DEFINITION_FIELDS)
        changed_definition = bool(changed_keys)
        if kpi.name != old_kpi_name:
            await _rename_kpi_references(db, model_id, kpi_id, old_kpi_name, kpi.name)

        if changed_definition and was_certified:
            kpi.certification_status = "draft"

        if changed_definition:
            await _create_kpi_version(
                db, kpi, current_user.email,
                f"Updated: {', '.join(changed_keys)}",
            )
        elif kpi.certification_status != prev_cert_status:
            # Bug-6264: a certification transition applied via PATCH is a
            # governance event; record a version row so the trail is traceable
            # even when no definition field changed.
            await _create_kpi_version(
                db, kpi, current_user.email,
                f"Certification: {prev_cert_status} -> {kpi.certification_status}",
            )

        canvas_history = None
        if before is not None and changed_fields:
            after = await _canvas_kpi_definition(db, kpi)
            if after is not None:
                replay = {
                    "before": {key: before[key] for key in history_fields if key in before},
                    "after": {key: after[key] for key in history_fields if key in after},
                }
                try:
                    for payload in replay.values():
                        replay_body = KPIUpdate.model_validate(payload)
                        _validate_presentation_bands(replay_body.presentation_meta)
                except (ValidationError, HTTPException):
                    pass
                else:
                    canvas_history = replay
        if changed_fields:
            await audit_required(
                db, action="kpi.update", severity="info",
                actor_email=current_user.email,
                target_type="kpi", target_id=kpi.id,
                target_name=kpi.display_name or kpi.name,
                detail={"fields": sorted(changed_fields)},
            )
            await db.commit()
        else:
            # Discard the identical assignments so no row is written, and the
            # draft revision the lock moved with them.
            await db.rollback()
            discard_draft_change()
        await db.refresh(kpi)

        # Definition changes can alter a direct or target-only dependency.
        # Evict the complete reverse closure; the cache-key fingerprint covers
        # sibling replicas that cannot receive this in-process eviction.
        if changed_fields:
            await _invalidate_kpi_and_dependents(
                db, model_id, kpi_id, old_kpi_name, kpi.name,
                prior_parent_kpi_id=old_parent_kpi_id,
            )

        response_fields = _kpi_read_response(kpi).model_dump()
        if capture_history:
            response_fields["canvas_history"] = canvas_history
        return KPIUpdateResponse(**response_fields, content_changed=bool(changed_fields))
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.delete(
    "/{kpi_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    responses={200: {"model": CanvasKPICreate | None}},
    dependencies=[require_role("modeler")],
)
async def delete_kpi(
    model_id: UUID,
    kpi_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
    capture_history: Annotated[bool, Query()] = False,
    replay_history: Annotated[bool, Query()] = False,
    expected_child_ids: Annotated[list[UUID] | None, Query()] = None,
) -> Response | None:
    async for db in get_tenant_db(current_user.tenant_id):
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (read-modify-write: entity read UNDER lock)
        # Bug-7982: serialise KPI definition/governance writes against Save/revert.
        kpi = await load_scoped_record(db, KPI, kpi_id, model_id=model_id)
        if kpi is None:
            raise HTTPException(status_code=404, detail="KPI not found")
        history = await _canvas_kpi_definition(db, kpi) if capture_history else None
        if history is not None:
            history.pop("certification_status")
            try:
                replay_body = KPICreate.model_validate(history)
                _validate_presentation_bands(replay_body.presentation_meta)
                history = replay_body.model_dump(mode="json", exclude_unset=True)
            except (ValidationError, HTTPException):
                history = None
        model_kpis = list((await db.execute(
            select(KPI).where(KPI.model_id == model_id)
        )).scalars().all())
        children = [row for row in model_kpis if row.parent_kpi_id == kpi.id]
        if replay_history and (
            {child.id for child in children} != set(expected_child_ids or ())
            or history is None
        ):
            raise HTTPException(status_code=409, detail="The KPI's composition has changed.")
        if history is not None and children:
            history["composition_recovery"] = CompositionRecovery(
                child_ids=[child.id for child in children],
                signature=_composition_signature(current_user.tenant_id, model_id, kpi.name, children),
            ).model_dump(mode="json")
        kpi_name = kpi.display_name or kpi.name
        # Deletion takes effect immediately, so a kpi() reference to this KPI
        # would leave its consumer naming nothing. Those references go first.
        consumers = sorted(
            row.display_name or row.name
            for row in model_kpis
            if row.id != kpi_id and kpi.name in _kpi_definition_references(row)
        )
        if consumers:
            raise HTTPException(
                status_code=409,
                detail=(
                    f'KPI "{kpi_name}" is used by {", ".join(consumers)}. '
                    "Remove those references before deleting it."
                ),
            )
        # Unpublished definitions can be republished without a new model deployment.
        if any(row.id != kpi_id for row in model_kpis):
            model = await db.get(Model, model_id)
            if model is not None and getattr(model, "deployed_version_id", None) is not None:
                try:
                    resolved, _ = await resolve_served_kpis(db, model, model_kpis)
                except KpiSnapshotInvalidError as exc:
                    raise HTTPException(
                        status_code=409, detail=f"{KpiSnapshotInvalidError.error_code}: {exc}",
                    ) from exc
                served = {item.kpi.id: item.kpi for item in resolved}
                if (published := served.get(kpi_id)) is not None:
                    consumers = sorted(
                        row.display_name or row.name
                        for row in served.values()
                        if row.id != kpi_id and published.name in _kpi_definition_references(row)
                    )
                    if consumers:
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                f'KPI "{published.name}" is used in the deployed model by '
                                f'{", ".join(consumers)}. Remove those references, then save and deploy '
                                "the model before deleting it."
                            ),
                        )
        await audit_required(
            db, action="kpi.delete", severity="warn",
            actor_email=current_user.email,
            target_type="kpi", target_id=kpi.id,
            target_name=kpi_name,
        )
        # Capture the reverse closure before deletion so target-only and
        # transitive consumers are still discoverable after the row is gone.
        invalidated_kpi_ids = _dependent_kpi_ids(model_kpis, kpi_id, {kpi.name})
        # Purge the soft-referencing translation/preference rows that have no
        # FK back to the KPI and would otherwise linger forever (F-029-15).
        await purge_entity_soft_references(db, model_id=model_id, entity_id=kpi_id)
        await db.delete(kpi)
        await db.commit()
        get_kpi_cache().invalidate_kpis(invalidated_kpi_ids)
        if capture_history:
            return JSONResponse(history)


# ---- Version History endpoints (Phase 4) ----

@router.get(
    "/{kpi_id}/versions",
    response_model=list[VersionResponse],
    dependencies=[require_role("viewer")],
)
async def list_kpi_versions(
    model_id: UUID,
    kpi_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
) -> list[VersionResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await db.get(Model, model_id)
        if model is None:
            raise HTTPException(status_code=404, detail="KPI not found")
        can_author = await caller_has_role(db, current_user, model.project_id, "modeler", model_id)
        await _load_visible_kpi_or_404(
            db, project_id=model.project_id, model_id=model_id, kpi_id=kpi_id,
            current_user=current_user, can_read_draft=can_author,
        )
        stmt = (
            select(KPIVersion)
            .where(KPIVersion.kpi_id == kpi_id)
            .order_by(KPIVersion.version_number.desc())
        )
        if not can_author:
            stmt = stmt.options(
                defer(KPIVersion.snapshot, raiseload=True),
                defer(KPIVersion.change_summary, raiseload=True),
            )
        rows = (await db.execute(stmt)).scalars().all()
        if can_author:
            return [VersionResponse.model_validate(row, from_attributes=True) for row in rows]
        return [
            VersionResponse(
                id=row.id, version_number=row.version_number,
                changed_by=row.changed_by, changed_at=row.changed_at, snapshot={},
            )
            for row in rows
        ]
    return []


@router.post(
    "/{kpi_id}/versions/{version_number}/revert",
    response_model=KPIResponse,
    dependencies=[require_role("modeler")],
)
async def revert_kpi_version(
    project_id: UUID,
    model_id: UUID,
    kpi_id: UUID,
    version_number: int,
    current_user: CurrentUser = Depends(get_current_user),
    persona_id: Annotated[UUID | None, Query()] = None,
    query_scope: Annotated[None, Depends(_requested_kpi_scope)] = None,
    validate_only: Annotated[bool, Query()] = False,
) -> KPIResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (read-modify-write: entity read UNDER lock)
        # Bug-7982: serialise KPI definition/governance writes against Save/revert.
        kpi = await load_scoped_record(db, KPI, kpi_id, model_id=model_id)
        if kpi is None:
            raise HTTPException(status_code=404, detail="KPI not found")
        result = await db.execute(
            select(KPIVersion)
            .where(KPIVersion.kpi_id == kpi_id)
            .where(KPIVersion.version_number == version_number)
        )
        version = result.scalar_one_or_none()
        if version is None:
            raise HTTPException(
                status_code=404,
                detail=f"Version {version_number} not found",
            )

        previous_kpi_name = kpi.name
        previous_parent_kpi_id = kpi.parent_kpi_id
        snap = dict(version.snapshot)
        if "business_definition" not in snap:
            raise HTTPException(
                status_code=409,
                detail="This version predates guided KPI history. Its filters and time settings cannot be verified.",
            )
        saved_value = None
        if snap["business_definition"]:
            saved_value = dict(snap)
            snap["business_definition"] = await _saved_business_target(
                db, model_id, kpi.id, snap, version_number=version_number,
            )
            snap.pop("expression", None)
        await _validate_and_compile_business_definition(db, model_id, snap, saved_value=saved_value)
        if "target_type" in snap:
            normalize_kpi_target(snap)
        else:
            normalize_kpi_target_update(
                {field: getattr(kpi, field) for field in KPI_TARGET_FIELDS},
                snap,
                editing=False,
            )
        # A restored formula or target may name a KPI, measure or dimension
        # deleted since this version was saved. Validate what the revert
        # writes as create and update do.
        await _validate_kpi_value_expression(db, model_id, snap)
        await _validate_kpi_target_expression(db, model_id, saved_target_expression(
            snap.get("target_type", kpi.target_type), snap.get("target_expression"),
        ))
        _validate_presentation_bands(snap.get("presentation_meta"))
        if snap.get("time_dimension_id") is not None:
            # Compilation can supply a UUID. Compare in the snapshot's JSON form.
            snap["time_dimension_id"] = str(snap["time_dimension_id"])
        if "target_value" in snap:
            snap["target_value"] = serialize_kpi_number(snap["target_value"])

        # Bug-6264 (mirror named-sets F-018-05): a revert restores the KPI
        # DEFINITION only, never governance. ``certification_status`` is
        # deliberately EXCLUDED from the restored fields so a modeler cannot
        # re-certify a KPI by reverting to a snapshot that was certified before
        # it was demoted — certify/deprecate require admin. The KPI keeps its
        # current certification status across the revert; a certified/shared KPI
        # whose reverted definition differs is demoted to draft below, matching
        # the auto-demote on definition change in update_kpi.
        prior_cert_status = kpi.certification_status
        # Bug-6613: compare the CURRENT definition against the snapshot using the
        # SAME serialisation the snapshot was written with (_kpi_snapshot_dict),
        # so every definition field participates — UUID FKs and numerics are
        # coerced identically on both sides, avoiding both false positives
        # (spurious over-demote) and false negatives (a modeler keeping a
        # certified badge after reverting a change confined to target_value /
        # target_measure_id / parent_kpi_id / time_dimension_id / weight /
        # trend_threshold, which an exclusion-based compare would have missed).
        current_snap = _kpi_snapshot_dict(kpi)
        if current_snap["target_type"] == "static":
            # The saved scalar value also normalizes the historical guided target.
            # Apply the same normalization to the current definition for comparison.
            current_snap["business_definition"] = sync_business_target(
                current_snap["business_definition"],
                {"target_type": "static", "target_value": current_snap["target_value"]},
            )
        # Compiler provenance can be backfilled by an otherwise identical restore.
        comparable_snap = dict(snap)
        for snapshot in (current_snap, comparable_snap):
            definition = snapshot["business_definition"]
            compiled = (definition or {}).get("_compiled") or {}
            if "target_expression" in compiled:
                snapshot["business_definition"] = {
                    **definition,
                    "_compiled": {key: value for key, value in compiled.items() if key != "target_expression"},
                }
        definition_changed = any(
            current_snap.get(k) != comparable_snap.get(k) for k in _DEFINITION_FIELDS
        )

        _validate_prior_period_target(snap, current=kpi)
        for field in ("inner_agg", "outer_agg"):
            try:
                validate_kpi_reduction_agg(snap.get(field))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"{field}: {exc}") from exc

        # Restore scalar fields from snapshot (certification_status excluded).
        _SCALAR_SNAP_FIELDS = (
            "name", "display_name", "description", "display_folder",
            "kpi_type", "expression", "calc_agg_mode",
            "inner_agg", "inner_grain", "outer_agg",
            "business_definition",
            "at_grain", "non_additive_agg", "carry_forward",
            "target_type", "target_expression", "target_period",
            "direction", "presentation_type", "presentation_meta",
            "trend_period", "trend_threshold", "trend_sparkline_periods",
            "format_token", "format_custom", "unit_label", "null_display_value",
            "weight", "indicator_type",
            "snapshot_frequency", "snapshot_retention",
            "status_graphic", "trend_graphic",
        )
        # Resolve UUID foreign keys before dependency-cycle validation and
        # validate_only preview so both validate the exact refs to be stored.
        snapshot_references = (
            ("parent_kpi_id", KPI, "parent KPI"),
            ("target_measure_id", Measure, "target measure"),
            ("time_dimension_id", Dimension, "calculation date dimension"),
        )
        resolved_fks: dict[str, UUID | None] = {}
        for fk_field, entity, label in snapshot_references:
            if fk_field not in snap:
                continue
            val = snap[fk_field]
            if val is None:
                resolved_fks[fk_field] = None
                continue
            unavailable_detail = (
                f"Version {version_number} cannot be restored because its {label} is unavailable in this model."
            )
            try:
                ref_id = UUID(str(val))
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=unavailable_detail) from exc
            reference = scoped_select(entity, model_id=model_id, project_id=project_id).where(entity.id == ref_id)
            if await db.scalar(reference.with_only_columns(entity.id)) is None:
                raise HTTPException(status_code=409, detail=unavailable_detail)
            resolved_fks[fk_field] = ref_id

        await _validate_prospective_kpi_dependencies(
            db, model_id, kpi, {**snap, **resolved_fks},
        )

        if validate_only or persona_id is not None or _kpi_query_scope.get():
            model = await db.get(Model, model_id)
            if model is None:
                raise HTTPException(status_code=404, detail="Model not found")
            recorded_surface = (_kpi_query_scope.get() or {}).get("_field_surface")
            if recorded_surface and str(model.deployed_version_id) != recorded_surface["deployed_version_id"]:
                raise HTTPException(status_code=409, detail="Deployed model changed; reload its field surface")
            persona = await resolve_effective_persona(
                db, current_user=current_user, model_id=model_id,
                requested_persona_id=persona_id,
            )
            # Qualify the exact definition this writer will restore, detached
            # from the live row. Legacy snapshots retain omitted current fields.
            candidate_fields = {column.key: getattr(kpi, column.key, None) for column in KPI.__table__.columns}
            for field in (*_SCALAR_SNAP_FIELDS, "target_value"):
                if field in snap:
                    candidate_fields[field] = snap[field]
            for fk_field, fk_val in resolved_fks.items():
                candidate_fields[fk_field] = fk_val
            candidate = build_served_kpi(candidate_fields, kpi)
            definitions, measures, served = await _kpi_visibility_rows(
                db, model, require_publication=False,
            )
            definitions[kpi.id] = candidate
            if not await _kpi_binds_for_persona(
                candidate, db=db, model=model,
                persona_id=str(persona.id) if persona else None,
                bearer=current_user.raw_token, kpis_by_id=definitions,
                measures=measures, served_rows=served, current_user=current_user,
                cache_verdict=False,
                bind_on_calendar_refusal=False,
            ):
                raise HTTPException(status_code=422, detail="Stored KPI definition is unavailable in the current query scope")
            if validate_only:
                return _kpi_read_response(candidate)

        for k in _SCALAR_SNAP_FIELDS:
            if k in snap:
                setattr(kpi, k, snap[k])

        # Restore numeric fields that need type coercion
        if "target_value" in snap:
            kpi.target_value = Decimal(str(snap["target_value"])) if snap["target_value"] is not None else None

        # Restore validated UUID foreign keys
        for fk_field, fk_val in resolved_fks.items():
            setattr(kpi, fk_field, fk_val)
        if kpi.name != previous_kpi_name:
            await _rename_kpi_references(db, model_id, kpi_id, previous_kpi_name, kpi.name)

        # Bug-6264: demote a certified/shared KPI to draft when the reverted
        # definition is not identical to the current one. This never ELEVATES
        # (certification_status was not restored from the snapshot), so a modeler
        # can only ever hold or lower the trust signal via revert — never mint it.
        if definition_changed and prior_cert_status in ("certified", "shared"):
            kpi.certification_status = "draft"

        await _create_kpi_version(
            db, kpi, current_user.email,
            f"Reverted to version {version_number}",
        )
        # Bug-6264: a revert is a governance-relevant action — it can demote a
        # certified/shared KPI to draft — so emit an audit row like update/
        # certify/deprecate do, recording any certification transition.
        await audit_required(
            db, action="kpi.revert", severity="info",
            actor_email=current_user.email,
            target_type="kpi", target_id=kpi.id,
            target_name=kpi.display_name or kpi.name,
            detail={
                "reverted_to_version": version_number,
                "certification_status": (
                    f"{prior_cert_status} -> {kpi.certification_status}"
                    if prior_cert_status != kpi.certification_status
                    else prior_cert_status
                ),
            },
        )
        await db.commit()
        await db.refresh(kpi)
        await _invalidate_kpi_and_dependents(
            db, model_id, kpi_id, previous_kpi_name, kpi.name,
            prior_parent_kpi_id=previous_parent_kpi_id,
        )
        return _kpi_read_response(kpi)
    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---- Certification endpoints (Phase 4) ----

@router.post(
    "/{kpi_id}/certify",
    response_model=KPIResponse,
    # Bug-9402 / Wave C decision #8: KPI certify/share/deprecate authority is
    # modeler+ (effective project/model binding), unified with the
    # certification-status PATCH. Lowered from admin so the floor matches the
    # decision; human tenant/system admins still bypass via require_role.
    dependencies=[require_role("modeler")],
)
async def certify_kpi(
    project_id: UUID,
    model_id: UUID,
    kpi_id: UUID,
    _body: CertifyRequest,
    current_user: CurrentUser = Depends(get_current_user),
) -> KPIResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (read-modify-write: entity read UNDER lock)
        # Bug-7982: serialise KPI definition/governance writes against Save/revert.
        kpi = await load_scoped_record(db, KPI, kpi_id, model_id=model_id)
        if kpi is None:
            raise HTTPException(status_code=404, detail="KPI not found")

        # Authority is modeler+ only (Wave C decision #8), enforced at the route
        # dependency ``require_role("modeler")`` above — which checks the caller's
        # EFFECTIVE project/model binding (not the coarse token role) and lets a
        # human tenant/system admin bypass. The former inner owner-or-privileged
        # re-check was dead code: every caller that reaches this body already
        # holds modeler+ (or is a human admin), so an owner-without-modeler can
        # never arrive here. Removed in the F-021-04 hard-cutover round-2 cleanup
        # (F1) — it neither widened nor narrowed real authority.
        if kpi.certification_status == "certified":
            return _kpi_read_response(kpi)
        kpi.certification_status = "certified"
        await _create_kpi_version(db, kpi, current_user.email, "Certified")
        await audit_required(
            db, action="kpi.certify", severity="warn",
            actor_email=current_user.email,
            target_type="kpi", target_id=kpi.id,
            target_name=kpi.display_name or kpi.name,
            detail={"certifier": current_user.email},
        )
        await db.commit()
        await db.refresh(kpi)
        return _kpi_read_response(kpi)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post(
    "/{kpi_id}/deprecate",
    response_model=KPIResponse,
    # Bug-9402 / Wave C decision #8: KPI certify/share/deprecate authority is
    # modeler+ (effective project/model binding), unified with the
    # certification-status PATCH. Lowered from admin so the floor matches the
    # decision; human tenant/system admins still bypass via require_role.
    dependencies=[require_role("modeler")],
)
async def deprecate_kpi(
    project_id: UUID,
    model_id: UUID,
    kpi_id: UUID,
    body: DeprecateRequest,
    current_user: CurrentUser = Depends(get_current_user),
) -> KPIResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (read-modify-write: entity read UNDER lock)
        # Bug-7982: serialise KPI definition/governance writes against Save/revert.
        kpi = await load_scoped_record(db, KPI, kpi_id, model_id=model_id)
        if kpi is None:
            raise HTTPException(status_code=404, detail="KPI not found")

        # Authority is modeler+ only (Wave C decision #8), enforced at the route
        # dependency ``require_role("modeler")`` above — which checks the caller's
        # EFFECTIVE project/model binding (not the coarse token role) and lets a
        # human tenant/system admin bypass. The former inner owner-or-privileged
        # re-check was dead code: every caller that reaches this body already
        # holds modeler+ (or is a human admin), so an owner-without-modeler can
        # never arrive here. Removed in the F-021-04 hard-cutover round-2 cleanup
        # (F1) — it neither widened nor narrowed real authority.

        # Bug-5259: validate replacement KPI exists and belongs to same model
        if body.replacement_id:
            replacement = await load_scoped_record(db, KPI, body.replacement_id, model_id=model_id)
            if replacement is None:
                raise HTTPException(
                    status_code=422,
                    detail="Replacement KPI not found in this model",
                )
            if replacement.id == kpi.id:
                raise HTTPException(
                    status_code=422,
                    detail="A KPI cannot replace itself",
                )

        kpi.certification_status = "deprecated"
        kpi.replacement_id = body.replacement_id
        summary = "Deprecated"
        if body.replacement_id:
            summary += f" (replacement: {body.replacement_id})"
        await _create_kpi_version(db, kpi, current_user.email, summary)
        await audit_required(
            db, action="kpi.deprecate", severity="warn",
            actor_email=current_user.email,
            target_type="kpi", target_id=kpi.id,
            target_name=kpi.display_name or kpi.name,
            detail={"replacement_id": str(body.replacement_id) if body.replacement_id else None},
        )
        await db.commit()
        await db.refresh(kpi)
        return _kpi_read_response(kpi)
    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---- Usage Tracking endpoint (Phase 5) ----

@router.post(
    "/{kpi_id}/usage",
    response_model=EntityUsageResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("viewer")],
)
async def report_kpi_usage(
    model_id: UUID,
    kpi_id: UUID,
    body: EntityUsageCreate,
    current_user: CurrentUser = Depends(get_current_user),
    persona_id: UUID | None = Query(default=None),
    query_scope: Annotated[None, Depends(_requested_kpi_scope)] = None,
) -> EntityUsageResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await db.get(Model, model_id)
        if model is None:
            raise HTTPException(status_code=404, detail="KPI not found")
        can_author = await caller_has_role(db, current_user, model.project_id, "modeler", model_id)
        await _load_visible_kpi_or_404(
            db, project_id=model.project_id, model_id=model_id, kpi_id=kpi_id,
            current_user=current_user, persona_id=persona_id, can_read_draft=can_author,
        )
        usage = KPIUsage(
            id=uuid4(),
            kpi_id=kpi_id,
            workbook_id=body.workbook_id,
            worksheet=body.worksheet,
            cell_reference=body.cell_reference,
            usage_type=body.usage_type,
            reported_by=(current_user.email or current_user.user_id or "").strip() or None,
            actor_account_id=current_user.account_id,
            reported_at=datetime.now(timezone.utc),
        )
        db.add(usage)
        try:
            await db.commit()
        except IntegrityError:
            # opus5 finding 8: usage is fire-and-forget telemetry; a concurrent
            # model revert (delete+reinsert of the KPI) can transiently fail the
            # FK check. Never surface a 500 to the Excel client — swallow it and
            # acknowledge from the in-memory record.
            await db.rollback()
            log.warning(
                "KPI usage insert for %s lost to a concurrent revert; "
                "acknowledged without persisting.", kpi_id,
            )
            return EntityUsageResponse.model_validate(usage, from_attributes=True)
        await db.refresh(usage)
        return EntityUsageResponse.model_validate(usage, from_attributes=True)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.get(
    "/{kpi_id}/usage",
    response_model=list[EntityUsageResponse],
    dependencies=[require_role("viewer")],
)
async def list_kpi_usage(
    model_id: UUID,
    kpi_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
    persona_id: UUID | None = Query(default=None),
    query_scope: Annotated[None, Depends(_requested_kpi_scope)] = None,
) -> list[EntityUsageResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await db.get(Model, model_id)
        if model is None:
            raise HTTPException(status_code=404, detail="KPI not found")
        can_author = await caller_has_role(db, current_user, model.project_id, "modeler", model_id)
        await _load_visible_kpi_or_404(
            db, project_id=model.project_id, model_id=model_id, kpi_id=kpi_id,
            current_user=current_user, persona_id=persona_id, can_read_draft=can_author,
        )
        result = await db.execute(
            select(KPIUsage)
            .where(KPIUsage.kpi_id == kpi_id, query_activity_scope(current_user, KPIUsage.actor_account_id))
            .order_by(KPIUsage.reported_at.desc())
        )
        return [EntityUsageResponse.model_validate(u, from_attributes=True) for u in result.scalars().all()]
    return []


# ---- Query-router bridge ----

# Bug-8453: the sentinel and the denial predicate now live in ONE place
# (``shared.security.execute_contract``) so every /execute consumer classifies a
# denial identically — a second private copy here is exactly how the other four
# consumers were able to drift. Re-exported under the name this module uses.
ROW_SECURITY_DENY_ALL_RULE_ID = _SHARED_DENY_ALL_RULE_ID

# Status label for a KPI whose evaluation is restricted by row security.
ROW_SECURITY_RESTRICTED_LABEL = "Restricted by row security"


def _absorb_security_rules(result: dict, security_sink: set[str] | None) -> None:
    """Record the router's applied row-security rule ids into *security_sink*.

    Out-parameter in the same style as ``sql_sink``: the scalar value pathway is
    left completely untouched (a denied query still legitimately yields no
    value), while the CAUSE of that emptiness becomes visible to the caller.
    Without this, "row security denied you every row" and "there is no data" are
    the same ``None`` — the Bug-8427 symptom.
    """
    if security_sink is None:
        return
    security_sink.update(security_rules_from_execute_response(result))


def row_security_denied_all(security_sink: set[str] | None) -> bool:
    """True when the router reported the deny-all coverage predicate.

    Bug-8453: delegates to the shared execute-contract predicate so the KPI
    evaluator and the other /execute consumers cannot drift apart.
    """
    return _shared_denied_all(security_sink)


def _stamp_row_security_restriction(resp, security_sink: set[str] | None):
    """Mark *resp* restricted, and REDACT it, when row security denied all rows.

    Applied on EVERY KPI evaluation exit (single, ad-hoc, batch) so the three
    endpoints cannot drift.

    Bug-8449 (Codex gate finding 3): this deliberately does NOT test
    ``value is None``. A deny-all rewrites the query to ``... WHERE 0 = 1``,
    and over an empty scan ``COUNT(*)`` / ``COUNT(DISTINCT x)`` return **0**,
    not NULL — as does any expression wrapped in ``COALESCE``. Gating on a null
    value therefore let a denied caller be shown an authoritative "0
    transactions" with no Restricted badge: a silently wrong business number,
    which is worse than the blank card this lane set out to explain.

    A denial is a GOVERNANCE outcome about the caller, never a measurement, so
    every derived numeric surface is cleared rather than merely unlabelled — a
    stale 0 in ``formatted_value``, a ``status`` band, or a trend arrow would
    each independently reassert the number the redaction is removing. Only the
    deny-all sentinel triggers this; a narrowing rule leaves a correct,
    caller-scoped value untouched.
    """
    if resp is None:
        return resp
    resp.security_rules_applied = sorted(security_sink or ())
    if not row_security_denied_all(security_sink):
        return resp

    resp.row_security_restricted = True
    resp.evaluation_failed = False
    resp.evaluation_failure_reason = None
    resp.status_label = ROW_SECURITY_RESTRICTED_LABEL
    # Scalar + its formatted twin.
    resp.value = None
    resp.value_str = None
    resp.formatted_value = None
    # Target / goal, and the variance derived from them.
    resp.target = None
    resp.goal = None
    resp.formatted_target = None
    resp.formatted_goal = None
    resp.formatted_variance = None
    resp.formatted_percentage_variance = None
    # Threshold scoring: a band, colour or needle position all restate the
    # redacted value on the gauge.
    resp.status = None
    resp.status_color = None
    resp.status_position = None
    resp.status_score = None
    resp.status_saturation = None
    resp.status_bands = None
    resp.status_scale_exponent = None
    # Trend: direction, percentages and the sparkline series.
    resp.trend = None
    resp.trend_label = None
    resp.trend_pct = None
    resp.trend_pct_normalised = None
    resp.trend_series = None
    return resp


async def _execute_via_router(
    model_id: UUID,
    query: str,
    bearer: str,
    timeout_s: float | None = None,
    persona_id: str | None = None,
    security_sink: set[str] | None = None,
    force_route: str | None = None,
) -> dict:
    """POST a SQL query to the query-router's /execute endpoint.

    When *security_sink* is supplied, the row-security rule ids the router
    applied to this execution are added to it (Bug-8449). Without *timeout_s*
    the call waits as long as the configured query timeout allows.
    """
    dry_run = _kpi_dry_run_sql.get()
    if dry_run is not None:
        dry_run.append(query)
        return {"rows": [{"value": 1.0}]}
    import httpx as _httpx
    url = f"{_settings.QUERY_ROUTER_URL}/api/v1/execute"
    # Bug-13236: the router waits on the source; end this task's read-only
    # metadata transactions first so they hold no locks meanwhile.
    await release_task_sessions()
    headers = {"Authorization": f"Bearer {bearer}"}
    # The query-router accepts the KPI-specific service scope only with this
    # rotating platform marker and client_kind="kpi". Forward it on the
    # model-service -> query-router hop; user-facing scorecard requests never
    # enter this helper.
    headers.update(internal_request_headers())
    body: dict = {
        "model_id": str(model_id),
        "raw_query": query,
        "protocol": "jdbc",
        # Bug-8070: declare the origin. Without it every KPI evaluation —
        # scheduled sweeps and interactive scorecard opens alike — was logged as
        # generic JDBC traffic, so an operator could not separate KPI workload
        # from BI-client workload and top-user, latency and route analyses all
        # told the wrong operational story. protocol stays "jdbc" because the SQL
        # must keep strict-parser treatment; client_kind is the attribution axis
        # (same pattern as drill/headless/plugin/agent).
        "client_kind": "kpi",
    }
    if persona_id is not None:
        body["persona_id"] = persona_id
    if force_route is not None:
        body["force_route"] = force_route
    body.update(_kpi_transport_scope())
    session_vars = _kpi_session_vars.get()
    if session_vars:
        body["session_vars"] = dict(session_vars)
    if timeout_s is None:
        timeout_s = source_query_wait_seconds()
    async with _httpx.AsyncClient(timeout=timeout_s) as client:
        try:
            resp = await client.post(url, json=body, headers=headers)
        except _httpx.ReadTimeout as exc:
            raise _SourceQueryError(SOURCE_QUERY_TIMED_OUT) from exc
        if resp.status_code == status.HTTP_408_REQUEST_TIMEOUT:
            # The router's timeout detail can contain connector diagnostics.
            raise _SourceQueryError(SOURCE_QUERY_TIMED_OUT)
        if resp.status_code >= 400:
            detail = router_refusal_text(resp)
            safe_detail = _safe_source_query_detail(detail)
            if safe_detail is not None:
                raise _SourceQueryError(safe_detail)
            raise ValueError(detail)
        payload = resp.json(parse_float=Decimal)
        _absorb_security_rules(payload, security_sink)
        lineage = _kpi_result_lineage.get()
        if lineage is not None:
            lineage.append(payload.get("bound_source_columns"))
        return payload


from shared.connector_qualify import safe_ident as _safe_ident


# ---------------------------------------------------------------------------
# Time-intelligence decomposition -- multi-query evaluation
# ---------------------------------------------------------------------------
# The query-router cannot resolve semantic measure names inside CTEs or
# window-function queries (they go through passthrough with table-name
# substitution only). TI evaluation is therefore decomposed into simple
# queries the router can bind, with aggregation done in Python.

_TI_INTERVAL_MAP = {
    "day": "1 day",
    "week": "7 days",
    "month": "1 month",
    "quarter": "3 months",
    "year": "1 year",
}

# Every TI type the decomposed evaluator below implements. Covers both the
# business-builder vocabulary and the wizard/formula DSL functions mapped
# through derive_ti_decomposition (F-017-01).
_DECOMPOSED_TI_TYPES = {
    "moving_avg", "trailing_sum", "prior_period", "growth_pct", "cagr",
    "period_to_date", "fiscal_period_to_date", "lag", "lead",
}


_ADHOC_TIMEOUT_S: float = 10.0

# Bug-6664: module-level bounded-concurrency semaphore for parallel period
# queries (moving_avg/trailing_sum). Module-level so that concurrent KPI
# evaluations (e.g. batch endpoint) share a single cap, preventing the
# router from being overwhelmed.
_PERIOD_CONCURRENCY = 4
_period_sem = asyncio.Semaphore(_PERIOD_CONCURRENCY)


async def _read_kpi_source_time(
    model_id, model_slug, time_column, bearer, *, select_expr, persona_id,
    timeout_s=None, sql_sink=None, security_sink=None, time_context=None, scope_where=None,
) -> KpiSourceTime:
    surface = (_kpi_query_scope.get() or {}).get("_field_surface") or {}
    return await (time_context or active_time_context()).reference_sql(
        _execute_via_router, model_id, model_slug, time_column, bearer,
        persona_id=persona_id, timeout_s=timeout_s, sql_sink=sql_sink,
        security_sink=security_sink, dry_run=_kpi_dry_run_sql.get() is not None,
        select_expr=select_expr, include_clock=True, scope_where=scope_where,
        fact_group_id=(surface.get("fact_group_id")
                       if surface.get("model_id") == str(model_id) else None),
    )


async def _capture_kpi_scope_time(
    expression, where_clause, model_id, model_slug, time_column, bearer, *,
    persona_id, security_sink, sql_sink=None, timeout_s=None,
) -> KpiSourceTime | None:
    if not depends_on_reference_time(where_clause):
        return None
    # The value's model operands bind the clock to the same source as the
    # calculation. COUNT ties them to the binding without scanning their rows.
    references = validate_expression(expression or "")
    names = dict.fromkeys([*references.referenced_measures, *references.referenced_dimensions])
    select_expr = " + ".join(f"COUNT({_safe_ident(name)})" for name in names) or "COUNT(*)"
    return await _read_kpi_source_time(
        model_id, model_slug, time_column, bearer, select_expr=select_expr,
        persona_id=persona_id, security_sink=security_sink, sql_sink=sql_sink, timeout_s=timeout_s,
        scope_where=where_clause,
    )


async def _evaluate_ti_decomposed(
    base_expression: str,
    model_id: UUID,
    model_slug: str,
    bearer: str,
    measure_map: dict,
    *,
    ti_type: str,
    ti_grain: str | None = None,
    ti_n_periods: int | None = None,
    time_column: str | None = None,
    time_window_start_sql: str | None = None,
    time_window_end_sql: str | None = None,
    time_window_end_inclusive: bool = False,
    filter_where_clause: str | None = None,
    persona_id: str | None = None,
    calc_agg_mode: str = "automatic",
    fiscal_year_start_month: int | None = None,
    calendar_type: str | None = None,
    use_bound_calendar: bool = False,
    at_grain: str | None = None,
    non_additive_agg: str | None = None,
    carry_forward: bool = False,
    inner_agg: str | None = None,
    inner_grain: str | None = None,
    outer_agg: str | None = None,
    sql_sink: list[str] | None = None,
    timeout_s: float | None = None,
    security_sink: set[str] | None = None,
    prior_grain: str | None = None,
    source_time: KpiSourceTime | None = None,
    _time_context=None,
    bind_only: bool = False,
) -> Decimal | float | None:
    """Evaluate a time-intelligence KPI via decomposed simple queries.

    Returns the source scalar or computed result, or None if insufficient data.
    Raises ValueError on query execution failure.

    Bug-8570: *at_grain* / *non_additive_agg* carry the KPI's semi-additive
    reduction into EVERY per-period query. Each period is reduced to its
    closing/average value BEFORE the time-intelligence arithmetic runs, which is
    what a "trailing 3 months of the closing balance" KPI actually means. The
    prior behaviour summed every row in the period (daily balances 100/120/90
    contributed 310 instead of the 90 closing balance) and was therefore
    fail-closed by the wrong-numbers wave; threading the reduction is the
    product-correct answer that replaces the refusal.

    L7B-01: *carry_forward* is the THIRD field of that same reduction and must
    be threaded with the other two. Bug-8570 threaded only the first two, so a
    KPI authoring all three evaluated under a configuration the modeller did
    not author — and the refusal it replaced had at least been honest. See
    ``_period_sql`` for the boundary the per-period window imposes on the fill.
    """
    from src.kpi_compiler import CompilerContext, compile_expression, interval_literal

    grain = ti_grain or "month"
    interval = _TI_INTERVAL_MAP.get(grain, "1 month")
    n = ti_n_periods or 3
    # Bug-7228: never fall back to a hardcoded "date" column.  Callers
    # must resolve a valid time column before entering decomposed evaluation.
    if not time_column:
        raise ValueError(
            "time_column is required for TI decomposed evaluation; "
            "callers must resolve the KPI's time dimension first"
        )
    time_col = _safe_ident(time_column)

    if at_grain:
        # Refuse an unsupported reduction before obtaining a source date.
        calendar_period_start_sql(
            at_grain.strip().lower(), time_col, calendar_type=calendar_type,
            fiscal_year_start_month=fiscal_year_start_month, bind_only=bind_only,
        )

    reference = "CURRENT_DATE"
    if prior_grain is not None:
        # Validate the outer shift against the same calendar as the inner calculation.
        calendar_period_start_sql(
            prior_grain, reference, calendar_type=calendar_type,
            fiscal_year_start_month=fiscal_year_start_month, bind_only=bind_only,
        )
        offset = interval_literal(1, prior_grain)
        reference = f"({reference}) - INTERVAL '{offset}'"
        if time_window_start_sql:
            time_window_start_sql = f"({time_window_start_sql}) - INTERVAL '{offset}'"
        if time_window_end_sql:
            time_window_end_sql = shift_window_end_sql(time_window_end_sql, offset)

    default_start = calendar_period_start_sql(
        grain, reference, calendar_type=calendar_type,
        fiscal_year_start_month=fiscal_year_start_month, bind_only=bind_only,
        fiscal_period=ti_type == "fiscal_period_to_date",
    )

    measure_aggs = {
        name: default_aggregation(m)
        for name, m in measure_map.items()
    }

    def _compile_base(expr: str) -> tuple[str, list[str]]:
        """Compile a base expression to a simple SELECT (no TI wrapping).

        Returns (select_expr, referenced_measure_names).

        L7B-01, enumeration note: this context deliberately carries NO
        semi-additive field, ``carry_forward`` included. It exists to obtain the
        bare ``select_expr`` (for the un-reduced per-period query and for the
        Bug-6831 COUNT(DISTINCT) check); ``select_expr`` is the aggregate
        expression alone and no reduction field can change it — every one of
        them shapes the SQL *around* it. Passing ``carry_forward`` here would
        also raise ``KPITimeContextError``, since this context binds no time
        column. The reduction is applied in ``_period_sql``, which builds its
        own context.
        """
        ctx = CompilerContext(
            model_slug=model_slug,
            calc_agg_mode=calc_agg_mode,
            default_agg="sum",
            measure_aggs=measure_aggs,
        )
        compiled = compile_expression(expr, ctx)
        return compiled.select_expr, compiled.measure_names

    select_expr, referenced_measures = _compile_base(base_expression)

    # Bug-6831: COUNT(DISTINCT) + trailing_sum/moving_avg guard.
    if ti_type in ("trailing_sum", "moving_avg"):
        _has_cd = (
            "COUNT(DISTINCT" in (select_expr or "").upper()
            or any(
                (measure_aggs.get(name) or "").upper() == "COUNT_DISTINCT"
                for name in referenced_measures
            )
        )
        if _has_cd:
            raise ValueError(
                f"COUNT(DISTINCT) measures cannot use {ti_type}. "
                f"Per-period decomposition would double-count distinct "
                f"values across period boundaries."
            )

    if source_time is None:
        source_time = await _read_kpi_source_time(
            model_id, model_slug, time_column, bearer, select_expr=select_expr,
            persona_id=persona_id, timeout_s=timeout_s, sql_sink=sql_sink,
            security_sink=security_sink, time_context=_time_context,
        )
    reference_sql = source_time.freeze(reference)
    authored_start = source_time.freeze(time_window_start_sql)
    authored_end = source_time.freeze(time_window_end_sql)
    end_inclusive = bool(authored_end and time_window_end_inclusive)
    end_op = "<=" if end_inclusive else "<"
    default_start = source_time.freeze(default_start)
    start_sql = authored_start or default_start
    default_end = exclusive_date_end_sql(reference)
    reference_end = source_time.freeze(default_end)
    end_sql = authored_end or reference_end
    filter_where_clause = source_time.freeze(filter_where_clause)

    async def _exec_scalar(sql: str) -> float | None:
        if sql_sink is not None:
            sql_sink.append(sql)
        result = await _execute_via_router(
            model_id, sql, bearer, timeout_s=timeout_s, persona_id=persona_id,
            security_sink=security_sink,
        )
        rows = result.get("rows", [])
        if rows:
            row = rows[0]
            if isinstance(row, dict):
                for v in row.values():
                    if v is None:
                        continue
                    try:
                        return kpi_number(v)
                    except (TypeError, ValueError):
                        continue
                return None
            elif isinstance(row, (list, tuple)) and row:
                return kpi_number(row[0]) if row[0] is not None else None
        return None

    async def _exec_period_values(n_periods: int) -> list[float]:
        """Query each period concurrently via bounded-semaphore gather."""
        anchor = calendar_period_start_sql(
            grain, window_end_anchor_sql(authored_end, end_inclusive, reference_sql),
            calendar_type=calendar_type,
            fiscal_year_start_month=fiscal_year_start_month,
            bind_only=bind_only,
        )

        async def _query_one(i: int) -> float | None:
            async with _period_sem:
                offset_start = f"({anchor}) - INTERVAL '{interval_literal(i, grain)}'"
                offset_end = (f"({anchor}) + INTERVAL '{interval_literal(1, grain)}'" if i == 0
                              else f"({anchor}) - INTERVAL '{interval_literal(i - 1, grain)}'")
                return await _exec_period_scalar(offset_start, offset_end)

        results = await asyncio.gather(*[_query_one(i) for i in range(n_periods)])
        return [v for v in results if v is not None]

    requires_sql_reduction = _requires_sql_reduction(
        at_grain=at_grain,
        non_additive_agg=non_additive_agg,
        carry_forward=carry_forward,
        inner_agg=inner_agg,
        outer_agg=outer_agg,
    )

    def _period_sql(start: str, end: str) -> str:
        """Build the per-period query for one time window.

        Bug-8570: when the KPI carries a semi-additive reduction, the period
        query must REDUCE (closing/average/min/max value per ``at_grain``
        bucket) instead of summing every row in the window. The compiler's
        semi-additive builder emits exactly that shape — a plain subquery, no
        CTE and no window function, so the query-router can still bind the
        semantic measure names — and ``CompilerContext.where_clause`` injects
        the period window into its innermost FROM scope.

        L7B-01: the dispatch mirrors ``compile_expression``'s own — the
        semi-additive branch on ``non_additive_agg or at_grain``, then the
        ``elif ctx.carry_forward`` branch that routes a carry-forward-only KPI
        through the same bucketed builder. Testing only the first two here made
        the per-period query answer a different question from the scalar the
        same compiler serves for the same KPI without time intelligence.

        Boundary of the fill on THIS path: the period window is injected as
        ``where_clause``, i.e. INSIDE the fill's own FROM scope, so the fill
        orders over the rows of one period only. It can carry forward from that
        window's first non-NULL bucket onwards and can never reach into the
        preceding period; a leading NULL bucket therefore stays NULL. That is
        the correct reading for a decomposed KPI — each period is an
        independently evaluated scalar — but it does mean the fill cannot
        rescue a period that is empty end to end (there is no row to carry
        into; see Bug-9481's sibling limitation for absent periods).
        """
        trailing_window = ti_type in ("moving_avg", "trailing_sum")
        # A trailing window ends with its anchor period and a period-to-date
        # window at the source's date; an authored window narrows them only.
        capped_window = trailing_window or ti_type in ("period_to_date", "fiscal_period_to_date")
        period_end_op = "<" if capped_window else end_op
        where_parts = [f"{time_col} >= {start}", f"{time_col} {period_end_op} {end}"]
        if capped_window:
            if authored_start:
                where_parts.append(f"{time_col} >= ({authored_start})")
            if authored_end:
                where_parts.append(f"{time_col} {end_op} ({authored_end})")
        if filter_where_clause:
            where_parts.append(filter_where_clause)
        where = " AND ".join(where_parts)
        if requires_sql_reduction:
            reduced_ctx = CompilerContext(
                model_slug=model_slug,
                calc_agg_mode=calc_agg_mode,
                default_agg="sum",
                measure_aggs=measure_aggs,
                time_column=time_column,
                calendar_type=calendar_type,
                fiscal_year_start_month=fiscal_year_start_month,
                at_grain=at_grain,
                non_additive_agg=non_additive_agg,
                carry_forward=carry_forward,
                inner_agg=inner_agg,
                inner_grain=inner_grain,
                outer_agg=outer_agg,
                use_bound_calendar=use_bound_calendar,
                where_clause=where,
                bind_only=bind_only,
            )
            return compile_expression(base_expression, reduced_ctx).sql
        model = _safe_ident(model_slug)
        # Bug-12984: an ungrouped COUNT returns zero for an absent period.
        # The compiler groups actual periods, so omit an empty population
        # here too. Bound dates are non-null; present all-null measures remain
        # real periods whose COUNT is zero.
        population = (f" HAVING COUNT({time_col}) > 0"
                      if ti_type in ("moving_avg", "trailing_sum") else "")
        return f"SELECT {select_expr} AS value FROM {model} WHERE {where}{population}"

    async def _exec_period_scalar(start: str, end: str) -> float | None:
        """Execute the per-period aggregation over a specific time window."""
        return await _exec_scalar(_period_sql(start, end))

    async def _exec_shifted_period(offset: str, *, forward: bool = False) -> float | None:
        op = "+" if forward else "-"
        shifted_start = f"({start_sql}) {op} INTERVAL '{offset}'"
        # Shift before freezing CURRENT_DATE so the helper retains the day boundary.
        shifted_end = source_time.freeze(
            shift_window_end_sql(time_window_end_sql or default_end, offset, forward=forward),
        )
        return await _exec_period_scalar(shifted_start, shifted_end)

    if ti_type == "moving_avg":
        values = await _exec_period_values(n)
        if not values:
            return None
        return calculate(operator.truediv, _sum_kpi_values(values), len(values))

    if ti_type == "trailing_sum":
        values = await _exec_period_values(n)
        if not values:
            return None
        return _sum_kpi_values(values)

    if ti_type == "prior_period":
        return await _exec_shifted_period(interval)

    if ti_type == "growth_pct":
        current_val = await _exec_period_scalar(start_sql, end_sql)
        prior_val = await _exec_shifted_period(interval)
        if current_val is None or prior_val is None or prior_val == 0:
            return None
        return calculate(operator.truediv, calculate(operator.sub, current_val, prior_val), prior_val.copy_abs())

    if ti_type == "cagr":
        n_cagr = ti_n_periods or 1
        current_val = await _exec_period_scalar(start_sql, end_sql)
        prior_val = await _exec_shifted_period(f"{n_cagr} year")
        if current_val is None or prior_val is None or prior_val <= 0:
            return None
        return calculate(operator.sub,
                         calculate(operator.pow, calculate(operator.truediv, current_val, prior_val),
                                   calculate(operator.truediv, 1, n_cagr)), 1)

    if ti_type in ("period_to_date", "fiscal_period_to_date"):
        return await _exec_period_scalar(default_start, reference_end)

    if ti_type in ("lag", "lead"):
        return await _exec_shifted_period(interval_literal(ti_n_periods or 1, grain), forward=ti_type == "lead")

    return None


def _sum_kpi_values(values):
    total = Decimal(0)
    for value in values:
        total = calculate(operator.add, total, value)
    return total


_AGG_FUNCS = {"sum", "count", "avg", "min", "max", "count_distinct"}


def _measure_value_sql(
    measure_name: str, model_slug: str, default_agg: str,
    where_clause: str | None = None,
) -> str:
    """Build the statement used by both Python evaluation and its bind probe."""
    agg = default_agg.lower() if default_agg.lower() in _AGG_FUNCS else "sum"
    if agg == "count_distinct":
        measure_expr = f"COUNT(DISTINCT {_safe_ident(measure_name)})"
    else:
        measure_expr = f"{agg.upper()}({_safe_ident(measure_name)})"
    sql = f"SELECT {measure_expr} FROM {_safe_ident(model_slug)}"
    if where_clause:
        sql += f" WHERE {where_clause}"
    return sql


async def _get_measure_value(
    model_id: UUID, measure_name: str, bearer: str, model_slug: str = "Model",
    default_agg: str = "sum", persona_id: str | None = None,
    where_clause: str | None = None,
    security_sink: set[str] | None = None,
) -> Decimal | float | None:
    """Execute a semantic measure query via SQL and return the scalar value.

    *where_clause* applies the KPI's business-definition filter/time-window
    scope so a measure-based target is resolved under the SAME slice as the
    value (F-017-14): "EMEA revenue" must compare against "EMEA target", not
    the unfiltered grand total.
    """
    sql = _measure_value_sql(measure_name, model_slug, default_agg, where_clause)
    try:
        result = await _execute_via_router(
            model_id, sql, bearer, persona_id=persona_id,
            security_sink=security_sink,
        )
    except Exception as exc:
        # Bug-6663: surface query failures instead of silently returning
        # None (which conflates QUERY FAILURE with NO DATA for measure-based
        # targets). Raise so the caller can label the KPI "Evaluation failed".
        log.warning("Measure query for %s failed: %s", measure_name, exc)
        raise
    rows = result.get("rows", [])
    if rows:
        row = rows[0]
        if isinstance(row, dict):
            for v in row.values():
                if v is None:
                    continue
                try:
                    return kpi_number(v)
                except (TypeError, ValueError):
                    continue
        elif isinstance(row, (list, tuple)) and row:
            return kpi_number(row[0]) if row[0] is not None else None
    cells = result.get("cells", [])
    if cells:
        cell = cells[0]
        if isinstance(cell, dict):
            return kpi_number(cell.get("value", 0))
        return kpi_number(cell) if cell is not None else None
    return None


# ---- Evaluation helpers ----


# Bug-10550: a KPI whose source query failed (connection error, source outage).
_SOURCE_QUERY_FAILED_LABEL = "Source query failed: {detail}"
_TARGET_QUERY_FAILED_LABEL = "Target query failed"
_MODEL_NOT_DEPLOYED_LABEL = (
    "Model is not deployed — deploy the model before evaluating KPIs"
)


class _SourceQueryError(ValueError):
    """An execution failure carrying the router's public source diagnostic."""

    @property
    def label(self) -> str:
        return _SOURCE_QUERY_FAILED_LABEL.format(detail=self)

    @property
    def target_label(self) -> str:
        return f"{_TARGET_QUERY_FAILED_LABEL}: {self}"


def _safe_source_query_detail(detail: str) -> str | None:
    """Keep the known source message and SQLSTATE from a router refusal."""
    public_detail, _, _ = detail.partition(" Source message: ")
    for message in CLIENT_MESSAGES.values():
        if not public_detail.startswith(message):
            continue
        suffix = public_detail[len(message):]
        if not suffix or re.fullmatch(r" \(Source error code [A-Z0-9]{5}\.\)", suffix):
            return public_detail
    return None


class _ModelNotDeployedError(RuntimeError):
    """Internal signal preserving the router's undeployed-model refusal."""


def _is_model_not_deployed_error(exc: BaseException) -> bool:
    return isinstance(exc, _ModelNotDeployedError) or "not deployed" in str(exc).lower()


def _raise_if_model_not_deployed(exc: BaseException) -> None:
    if _is_model_not_deployed_error(exc):
        if isinstance(exc, _ModelNotDeployedError):
            raise exc
        raise _ModelNotDeployedError(_MODEL_NOT_DEPLOYED_LABEL) from exc


async def _batch_get_measure_values(
    model_id: UUID,
    measure_names: list[str],
    bearer: str,
    model_slug: str,
    measure_map: dict[str, "Measure"],
    persona_id: str | None = None,
    security_sink: set[str] | None = None,
    where_clause: str | None = None,
) -> dict[str, Decimal | float | None]:
    """Fetch multiple measure values in a single query-router call.

    Builds a SELECT with one aggregate column per measure:
      SELECT SUM("Revenue") AS m0, AVG("Cost") AS m1 FROM "Model"

    Bug-8575: *where_clause* applies the KPI's business-definition scope
    (filters + time window) so the Python fallback answers the SAME filtered
    question as the SQL path. Without it, a KPI filtered to "EMEA" is answered
    with the unfiltered model-wide total, which is silently wrong.

    Falls back to individual calls if the batch query fails.
    """
    from shared.connector_qualify import safe_ident as _si

    if not measure_names:
        return {}

    # Build multi-column aggregate query
    selects: list[str] = []
    aliases: list[str] = []
    for i, name in enumerate(measure_names):
        m = measure_map.get(name)
        agg = default_aggregation(m) if m else "sum"
        agg = agg if agg in _AGG_FUNCS else "sum"
        alias = f"m{i}"
        if agg == "count_distinct":
            selects.append(f"COUNT(DISTINCT {_si(name)}) AS {alias}")
        else:
            selects.append(f"{agg.upper()}({_si(name)}) AS {alias}")
        aliases.append(alias)

    sql = f"SELECT {', '.join(selects)} FROM {_si(model_slug)}"
    if where_clause:
        sql += f" WHERE {where_clause}"
    result_map: dict[str, Decimal | float | None] = {n: None for n in measure_names}

    try:
        result = await _execute_via_router(
            model_id, sql, bearer, persona_id=persona_id,
            security_sink=security_sink,
        )
        rows = result.get("rows", [])
        if rows:
            row = rows[0]
            if isinstance(row, dict):
                for i, alias in enumerate(aliases):
                    v = row.get(alias)
                    if v is not None:
                        try:
                            result_map[measure_names[i]] = kpi_number(v)
                        except (TypeError, ValueError):
                            pass
            elif isinstance(row, (list, tuple)):
                for i, v in enumerate(row):
                    if i < len(measure_names) and v is not None:
                        try:
                            result_map[measure_names[i]] = kpi_number(v)
                        except (TypeError, ValueError):
                            pass
    except Exception as exc:
        _raise_if_model_not_deployed(exc)
        # Linked / separate FactGroup selection is decided from the FULL
        # measure set on one /execute call. Per-measure fallback would
        # re-select each measure alone and can answer a different population
        # (INNER-join filters, fan-out, cross-group alignment). Fail closed
        # for multi-measure KPIs instead of silently diverging from ordinary
        # multi-measure SQL. Single-measure keeps the individual fallback.
        if len(measure_names) > 1:
            log.warning(
                "Batch measure query failed for multi-measure KPI "
                "(refusing per-measure fallback): %s",
                exc,
            )
            raise
        log.warning("Batch measure query failed, falling back to individual: %s", exc)
        for name in measure_names:
            m = measure_map.get(name)
            agg = default_aggregation(m) if m else "sum"
            try:
                result_map[name] = await _get_measure_value(
                    model_id, name, bearer, model_slug, agg,
                    persona_id=persona_id,
                    where_clause=where_clause,
                    security_sink=security_sink,
                )
            except Exception as exc:  # noqa: BLE001
                _raise_if_model_not_deployed(exc)
                # A missing prefetch entry lets the governed evaluator report
                # a failed read separately from a successfully fetched NULL.
                del result_map[name]

    return result_map


# Sentinel value indicating the SQL compiler cannot handle this expression
_COMPILER_UNSUPPORTED = object()
# Sentinel indicating the SQL executed but failed (router/SQL error, not "no data")
_EVALUATION_ERROR = object()
# Bug-8568 (deep-review R6 finding 7). ``_EVALUATION_ERROR`` was overloaded:
# it meant BOTH "a correctness guard refused to serve this KPI" and "the
# router call raised" (a timeout, a 5xx, or the row-security 403). Those two
# need OPPOSITE dispositions, and conflating them cost the ad-hoc endpoint its
# Bug-8449 deny-all branch and made a transient timeout read as "check your
# expression". A refusal is deterministic and about the DEFINITION; an
# execution failure is transient and about the RUN. This sentinel is the
# first; ``_EVALUATION_ERROR`` keeps the second. Consumers treat them alike
# via ``_is_evaluation_failure`` except where the difference is the point.
_GUARD_REFUSED = object()
# Bug-8487: sentinel indicating the query-router refused because the model
# has no deployed snapshot. All three evaluate endpoints must surface this
# consistently rather than masking it as "no data" or a generic failure.
_MODEL_NOT_DEPLOYED = object()

def _is_evaluation_failure(value: object) -> bool:
    """True for any 'this KPI produced no value' sentinel."""
    return (
        value in (_EVALUATION_ERROR, _GUARD_REFUSED, _MODEL_NOT_DEPLOYED)
        or isinstance(value, (_SourceQueryError, _TIDecompositionFailed))
    )


# Sentinel indicating a time-intelligence expression with no time dimension
# bound -- the KPI needs a time dimension before it can evaluate.
_TI_NO_TIME_DIMENSION = object()

_TI_NO_TIME_DIMENSION_LABEL = (
    "Evaluation failed — this time-intelligence KPI needs a time dimension"
)

# Bug-8569 [wrong numbers]. The VALUE leg passed ~25 arguments to
# ``_evaluate_expression_via_sql``; the TARGET leg at the same three endpoints
# passed six. Value and target were therefore computed under DIFFERENT rules and
# the verdict beside a correct headline number was wrong — a semi-additive
# closing balance of 90 compared against a target SUM of 600 reads 15%
# attainment instead of 50%, an April fiscal year compared its
# fiscal-period-to-date target against a January window, and a "last 90 days"
# value was compared against a target over the last calendar period.
#
# The fix is structural: each site builds ONE kwargs block for the value leg and
# derives the target leg from it by removing only the keys that describe the
# VALUE EXPRESSION'S OWN shape. Those must never be reused, because the target
# is a DIFFERENT expression: ``ti_type`` + ``base_expression`` would make the
# decomposed branch evaluate the value's base expression and return it as the
# target, and ``share_*`` would rank the target as if it were the share KPI.
# The target's own time intelligence is derived from the target expression
# itself by ``derive_ti_decomposition``.
_VALUE_ONLY_LEG_KEYS = frozenset({
    "guided_formula_expression",
    "ti_type",
    "ti_grain",
    "ti_n_periods",
    "base_expression",
    "share_type",
    "share_dimension",
    "share_n",
})


def _target_leg_kwargs(value_leg_kwargs: dict) -> dict:
    """Derive the TARGET leg's evaluation context from the VALUE leg's (Bug-8569).

    Everything that describes the SLICE and the REDUCTION rules is shared, so
    both legs answer the same question; only the value expression's own
    decomposition/share metadata is dropped.
    """
    return {
        k: v for k, v in value_leg_kwargs.items()
        if k not in _VALUE_ONLY_LEG_KEYS
    }


class _TIDecompositionFailed:
    """Sentinel-with-detail: a derived (wizard/formula) time-intelligence
    decomposition failed at evaluation time.

    The legacy fall-through would re-compile the expression into
    window-over-aggregate SQL the query-router is known to reject, wasting a
    router round-trip and masking the real cause behind a generic error.
    Derived-TI failures therefore fail loud here with the precise cause.
    """

    def __init__(self, detail: str) -> None:
        self.detail = detail

    @property
    def label(self) -> str:
        return f"Time-intelligence evaluation failed — {self.detail}"


class _KPIPeriodRefused(_TIDecompositionFailed):
    """A period calculation cannot serve the requested definition."""

    _TARGET_LABEL_PREFIX = "Time-intelligence evaluation failed for target — "

    @property
    def target_label(self) -> str:
        return f"{self._TARGET_LABEL_PREFIX}{self.detail}"


class _KPICalendarRefused(_KPIPeriodRefused):
    """A calculation requires calendar periods it cannot use."""

    def window_response(
        self, kpi: KPI, security_rules: set[str] | None = None,
    ) -> KPIEvaluateResponse:
        # A composite's own date scope applies to its target. Preserve the
        # refusal when the batch finalizes the composite from its children.
        label = self.target_label if kpi.kpi_type == "composite" else self.label
        return _failed_evaluation(kpi.id, label, security_rules)

    @classmethod
    def is_target_response(cls, response: KPIEvaluateResponse) -> bool:
        reason = response.evaluation_failure_reason or ""
        return response.evaluation_failed and reason.startswith(cls._TARGET_LABEL_PREFIX)


# Maximum levels of composite-of-composite nesting in the evaluation graph.
# Deeper hierarchies fail loud instead of returning silent placeholder values.
_MAX_COMPOSITE_DEPTH = 5

_COMPOSITE_CYCLE_LABEL = (
    "Composite evaluation failed — circular composite reference"
)
_COMPOSITE_DEPTH_LABEL = (
    "Composite evaluation failed — composite nesting deeper than "
    f"{_MAX_COMPOSITE_DEPTH} levels"
)


_ALL_COMPOSITE_CHILDREN_FAILED_LABEL = "Evaluation failed — every child KPI errored"


def _record_evaluation_failure(resp: KPIEvaluateResponse, reason: str) -> KPIEvaluateResponse:
    resp.evaluation_failed = True
    resp.evaluation_failure_reason = reason
    # A matched band without a status keeps its own label.
    if resp.status is None and resp.status_position is None:
        resp.status_label = reason
    return resp


def _failed_evaluation(
    kpi_id: UUID, reason: str, security_rules: set[str] | None = None,
) -> KPIEvaluateResponse:
    return _stamp_row_security_restriction(
        _record_evaluation_failure(KPIEvaluateResponse(kpi_id=kpi_id), reason),
        security_rules,
    )


def _child_error_reason(
    response: "KPIEvaluateResponse",
) -> str | None:
    """Use the evaluation outcome, giving a composite's own target failure precedence."""
    if response.row_security_restricted:
        return None
    if response.evaluation_failed:
        reason = response.evaluation_failure_reason or response.status_label
        if reason == _ALL_COMPOSITE_CHILDREN_FAILED_LABEL and response.errored_children:
            return response.errored_children[0]["error_reason"]
        return reason or "Evaluation failed"
    return None


def _apply_composite_signal(
    resp: "KPIEvaluateResponse", result: "CompositeResult | None",
) -> "KPIEvaluateResponse":
    """Stamp the Bug-4255 composite health signal onto a finalized response.

    ``composite_status`` is always set for a composite (even "ok"), so a
    consumer can tell a composite from a non-composite and react to a
    ``degraded`` / ``error`` state. ``errored_children`` lists the failed
    children with their reasons; an empty list means no child errored.
    """
    if result is None:
        return resp
    resp.composite_status = result.status
    resp.errored_children = [
        {
            "kpi_id": ec.kpi_id,
            "kpi_name": ec.kpi_name,
            "error_reason": ec.error_reason,
        }
        for ec in result.errored_children
    ]
    if result.errored_children and not resp.evaluation_failed:
        reason = (
            _ALL_COMPOSITE_CHILDREN_FAILED_LABEL if result.status == COMPOSITE_STATUS_ERROR
            else result.errored_children[0].error_reason
        )
        _record_evaluation_failure(resp, reason)
    return resp


def _dependency_failure_response(
    kpi_id: UUID, reasons: list[str], security_rules: set[str] | None,
) -> KPIEvaluateResponse | None:
    if reasons:
        return _failed_evaluation(kpi_id, reasons[0], security_rules)
    return None


def _apply_composite_result(
    resp: "KPIEvaluateResponse",
    result: "CompositeResult | None",
    security_sink: set[str] | None = None,
) -> "KPIEvaluateResponse":
    """Apply composite health and governance outcomes to one response."""
    resp = _apply_composite_signal(resp, result)
    if result is not None and result.status == COMPOSITE_STATUS_RESTRICTED:
        if security_sink is None:
            security_sink = set()
        security_sink.add(ROW_SECURITY_DENY_ALL_RULE_ID)
    return _stamp_row_security_restriction(resp, security_sink)


# Bug-7219: kpi_latest helpers extracted to kpi_latest.py
from shared.db.kpi_eval_generation import (  # noqa: E402
    allocate_kpi_eval_marker,
    clamp_supplied_marker,
)
from shared.db.kpi_latest_write import KpiPublishOutcome  # noqa: E402
from shared.db.transaction_release import release_task_sessions
from src.api.kpi_latest import (  # noqa: E402
    _kpi_latest_value_tuple,  # noqa: F401 - re-export kept for `from src.api.kpis import X` callers
    _STATUS_LABEL_MAX_LEN,  # noqa: F401 - re-export; tests/test_kpi_latest_upsert.py imports it
    _truncate_status_label,  # noqa: F401 - re-export; tests/test_kpi_latest_upsert.py imports it
    _upsert_kpi_latest_batch,
)


def _requires_sql_reduction(
    *,
    at_grain: str | None,
    non_additive_agg: str | None,
    carry_forward: bool | None,
    inner_agg: str | None,
    outer_agg: str | None,
) -> bool:
    """The Python evaluator cannot apply these KPI reductions."""
    return bool(at_grain or non_additive_agg or carry_forward or (inner_agg and outer_agg))


async def _evaluate_expression_via_sql(
    expression: str,
    model_id: UUID,
    model_slug: str,
    bearer: str,
    measure_map: dict[str, Measure],
    ctx: EvaluationContext,
    time_column: str | None = None,
    calendar_type: str | None = None,
    fiscal_year_start_month: int | None = None,
    *,
    use_bound_calendar: bool = False,
    at_grain: str | None = None,
    non_additive_agg: str | None = None,
    carry_forward: bool = False,
    inner_agg: str | None = None,
    inner_grain: str | None = None,
    outer_agg: str | None = None,
    persona_id: str | None = None,
    where_clause: str | None = None,
    filter_where_clause: str | None = None,
    time_where_clause: str | None = None,
    guided_formula_expression: str | None = None,
    ti_type: str | None = None,
    ti_grain: str | None = None,
    ti_n_periods: int | None = None,
    base_expression: str | None = None,
    time_window_start_sql: str | None = None,
    time_window_end_sql: str | None = None,
    time_window_end_inclusive: bool = False,
    share_type: str | None = None,
    share_dimension: str | None = None,
    share_n: int | None = None,
    filter_predicate_list: list[str] | None = None,
    sql_sink: list[str] | None = None,
    timeout_s: float | None = None,
    security_sink: set[str] | None = None,
    bind_on_calendar_refusal: bool = False,
    source_time: KpiSourceTime | None = None,
) -> Decimal | float | object | None:
    """Compile a KPI expression to SQL and execute via the query-router.

    When *sql_sink* is provided, every SQL statement sent to the query gateway
    is appended to it (in execution order) so callers can surface the exact
    SQL — used by the builder's "Show SQL" preview.

    When *security_sink* is provided, the row-security rule ids the router
    applied are added to it (Bug-8449), so a caller can tell a value of ``None``
    caused by a row-security DENIAL from one caused by an empty result set.

    Returns the scalar float result, None if no data, or _COMPILER_UNSUPPORTED
    if the expression contains features that can't be compiled to SQL
    (KPI cross-references inside time functions).
    """
    # Bug-6252 (deep-review R4 finding 1) -- ONE invariant, enforced ONCE.
    #
    # A KPI carrying at_grain / non_additive_agg must NEVER reach the Python
    # evaluator. That evaluator applies no at_grain bucketing and no
    # semi-additive reduction at all: ``_get_measure_value`` emits a bare
    # ``SELECT SUM("balance") FROM "<model>"``, so a daily-balance KPI over
    # 100/120/90 reports 310 instead of the 90 closing balance -- and without
    # the time window, since ``_build_measure_provider`` passes no
    # where_clause. On a pct_change shape the divergence even flips sign
    # (-10% becomes +3.3%).
    #
    # R3 fixed this at ONE exit (the decomposed-TI branch). There are THREE:
    # a nested TI expression returns _COMPILER_UNSUPPORTED before that branch
    # is reached, and a kpi() cross-reference compiles WITH the semi-additive
    # context and then throws the compiled SQL away. Guarding exits one at a
    # time is how this bug has now been declared closed three times, so the
    # rule lives here instead: every route to the Python evaluator goes
    # through ``_python_fallback()``, which refuses when a reduction was
    # requested.
    #
    # Reducing correctly on those paths is the right product answer and is
    # filed separately; it is a real change to TI/kpi-ref evaluation
    # semantics and must not be improvised inside a correctness fix.
    # Bug-9486: carry_forward is the third reduction field (with at_grain /
    # non_additive_agg). Omitting it let carry_forward-only nested TI / kpi-ref
    # fall through to a bare model-wide SUM.
    requires_sql_reduction = _requires_sql_reduction(
        at_grain=at_grain,
        non_additive_agg=non_additive_agg,
        carry_forward=carry_forward,
        inner_agg=inner_agg,
        outer_agg=outer_agg,
    )
    aggregate_of_aggregate = bool(inner_agg and outer_agg)
    bind_only = bind_on_calendar_refusal and _kpi_dry_run_sql.get() is not None

    def _python_fallback(reason: str):
        """Hand off to the Python evaluator, or refuse if it cannot be correct."""
        if requires_sql_reduction:
            log.error(
                "KPI needs the Python evaluator (%s), which cannot apply its aggregation settings",
                reason,
            )
            return _GUARD_REFUSED
        return _COMPILER_UNSUPPORTED

    try:
        formula = effective_kpi_formula(expression, {
            "expression": guided_formula_expression, "ti_type": ti_type,
            "ti_grain": ti_grain, "ti_n_periods": ti_n_periods, "base_expression": base_expression,
            "share_type": share_type, "share_dimension": share_dimension, "share_n": share_n,
        })
    except KPIUnsupportedPriorPeriodError as exc:
        if _kpi_dry_run_sql.get() is None:
            return _KPIPeriodRefused(str(exc))
        return _python_fallback("unsupported period calculation")
    ti_type, ti_grain, ti_n_periods, base_expression = (
        formula.get(key) for key in ("ti_type", "ti_grain", "ti_n_periods", "base_expression")
    )
    share_type, share_dimension, share_n = (
        formula.get(key) for key in ("share_type", "share_dimension", "share_n")
    )
    if ti_type and not time_column:
        return _TI_NO_TIME_DIMENSION
    if not ti_type and expression_has_time_intelligence(expression):
        return _python_fallback("nested time intelligence")

    # The scalar compiler and the period evaluator each apply only
    # one grouping rule. Carry-forward works over the chosen reduction.
    if (non_additive_agg or at_grain) and (share_type or aggregate_of_aggregate):
        log.error("KPI combines semi-additive aggregation with a second reduction")
        return _GUARD_REFUSED
    if carry_forward and share_type:
        log.error("KPI combines carry-forward with share/rank")
        return _GUARD_REFUSED

    if ti_type:
        if ti_type not in _DECOMPOSED_TI_TYPES or not base_expression:
            return _TIDecompositionFailed("KPI time calculation has no supported period definition")
        # Bug-6252 (deep-review R3 finding 2) / Bug-8570 [wrong numbers].
        #
        # This DECOMPOSED-TI branch is taken BEFORE the semi-additive
        # CompilerContext is built below. ``_evaluate_ti_decomposed`` used to
        # receive neither ``at_grain`` nor ``non_additive_agg``, so each
        # per-period query was a plain SUM over every row in the period with no
        # reduction at all: for daily balances 100/120/90 a month contributed
        # 310 instead of the 90 closing balance. Bug-6252 fail-closed that
        # combination, which stopped the wrong number but denied an ordinary
        # finance shape (a trailing-3-month view of a closing balance).
        #
        # Bug-8570 supplies the product-correct answer instead of the refusal:
        # the reduction is threaded INTO each per-period query, so every period
        # reduces to its closing/average value BEFORE the time-intelligence
        # arithmetic. The emitted per-period SQL is the compiler's own
        # semi-additive subquery — the same shape already served for a
        # non-TI semi-additive KPI, and router-bindable for the same reason.
        #
        # L7B-01: the reduction is THREE fields, not two. Bug-8570 threaded
        # at_grain and non_additive_agg and left carry_forward behind, so the
        # shape it un-refused evaluated under a configuration the modeller did
        # not author. All three travel together from here; anything added to
        # the semi-additive vocabulary must be added at this call site, in
        # ``_period_sql``'s dispatch, and in ``reduced_ctx`` together.
        #
        # Bug-7228: guard against missing time column on the business-builder
        # path, matching the derived-TI guard above.  Without this, the
        # evaluator falls through to a hardcoded "date" column default which
        # silently produces wrong numbers or a cryptic error.
        if not time_column:
            return _TI_NO_TIME_DIMENSION
        try:
            result = await _evaluate_ti_decomposed(
                base_expression, model_id, model_slug, bearer, measure_map,
                ti_type=ti_type,
                ti_grain=ti_grain,
                ti_n_periods=ti_n_periods,
                time_column=time_column,
                time_window_start_sql=time_window_start_sql,
                time_window_end_sql=time_window_end_sql,
                time_window_end_inclusive=time_window_end_inclusive,
                filter_where_clause=filter_where_clause,
                persona_id=persona_id,
                calc_agg_mode=ctx.calc_agg_mode,
                fiscal_year_start_month=fiscal_year_start_month,
                calendar_type=calendar_type,
                use_bound_calendar=use_bound_calendar,
                at_grain=at_grain,
                non_additive_agg=non_additive_agg,
                carry_forward=carry_forward,
                inner_agg=inner_agg,
                inner_grain=inner_grain,
                outer_agg=outer_agg,
                sql_sink=sql_sink,
                timeout_s=timeout_s,
                security_sink=security_sink,
                bind_only=bind_only,
                prior_grain=formula.get("prior_grain"),
                source_time=source_time,
            )
            return result
        except _SourceQueryError as exc:
            return exc
        except KPIUnsupportedCalendarError as exc:
            return _KPICalendarRefused(str(exc))
        except KPIUnsupportedAggregationError:
            # Bug-8570: the reduction itself is unusable (an unrecognised
            # reducer, a non-keyword at_grain, or no bound time column). Fail
            # the KPI closed — never fall through to the un-reduced per-period
            # SUM this threading exists to replace.
            log.error(
                "KPI time intelligence (%s) carries an unusable semi-additive "
                "reduction (at_grain=%s, non_additive_agg=%s); refusing to "
                "serve rather than returning an un-reduced per-period sum",
                ti_type, at_grain, non_additive_agg,
            )
            return _GUARD_REFUSED
        except Exception as exc:
            if _is_model_not_deployed_error(exc):
                return _MODEL_NOT_DEPLOYED
            # Bug-7225: both derived AND business-builder TI must fail loud
            # when the decomposed evaluation fails.  The CTE compiler
            # fall-through uses different window semantics (includes partial
            # current period, anchors on DATE_TRUNC buckets instead of
            # offset intervals), so a silent switch changes the KPI's
            # number — a wrong-number-on-fallback defect.
            log.error(
                "TI decomposed evaluation failed (%s %s n=%s): %s",
                ti_type, ti_grain, ti_n_periods, exc,
            )
            return _TIDecompositionFailed(str(exc))

    try:
        measure_aggs = {
            name: default_aggregation(m)
            for name, m in measure_map.items()
        }
        compiler_ctx = CompilerContext(
            model_slug=model_slug,
            calc_agg_mode=ctx.calc_agg_mode,
            default_agg="sum",
            measure_aggs=measure_aggs,
            time_column=time_column,
            calendar_type=calendar_type,
            fiscal_year_start_month=fiscal_year_start_month,
            at_grain=at_grain,
            non_additive_agg=non_additive_agg,
            carry_forward=carry_forward,
            inner_agg=inner_agg,
            inner_grain=inner_grain,
            outer_agg=outer_agg,
            where_clause=where_clause,
            filter_where_clause=filter_where_clause,
            time_where_clause=time_where_clause,
            base_expression=base_expression,
            share_type=share_type,
            share_dimension=share_dimension,
            share_n=share_n,
            filter_predicate_list=filter_predicate_list,
            bind_only=bind_only,
            use_bound_calendar=use_bound_calendar,
        )
        compiled = compile_expression(expression, compiler_ctx)
    except KPIUnsupportedCalendarError as exc:
        return _KPICalendarRefused(str(exc))
    except KPIUnsupportedAggregationError:
        # Bug-6252 (deep-review finding 2): MUST precede the generic catch.
        # Downgrading this to _COMPILER_UNSUPPORTED sends the KPI to the Python
        # evaluator, which applies NO at_grain bucketing and NO semi-additive
        # reduction — so an unsupported reducer would still serve the plain
        # model-wide SUM (the sum of every day's balance instead of the closing
        # balance), silently, with a legitimate-looking number in the cell.
        # Fail the KPI closed instead, exactly as the sibling
        # ``has_ungrouped_window`` check below does for the same reason.
        # Bug-8573/Bug-9233: ``KPITimeContextError`` subclasses this type, so an
        # unresolvable time column or a non-keyword ``at_grain`` lands here too
        # and gets the same fail-closed disposition — never the Python evaluator,
        # which would serve the un-reduced model-wide SUM.
        log.error(
            "KPI expression carries an unsupported semi-additive aggregation, "
            "an unusable at_grain, or no bound time dimension; refusing to "
            "serve rather than falling back to an un-reduced sum",
            exc_info=True,
        )
        return _GUARD_REFUSED
    except Exception:
        return _python_fallback("expression could not be compiled")

    # KPI cross-refs can't be compiled to SQL — fall back to Python evaluator
    if compiled.kpi_names:
        return _python_fallback("expression references another KPI")

    # F-017-22: share_of_total()/rank_over() in a plain expression (no grouped
    # share CTE) degenerate to share 1 / rank 1 over a single ungrouped row.
    # Fail closed rather than serve a silently-wrong number — these belong in
    # the builder's share_rank family (grouped CTE path).
    if compiled.has_ungrouped_window:
        log.warning(
            "share_of_total/rank_over used outside a grouped share context; "
            "failing closed (would yield degenerate single-row window).",
        )
        return _GUARD_REFUSED

    sql = compiled.sql
    if sql_sink is not None:
        sql_sink.append(sql)

    try:
        result = await _execute_via_router(
            model_id, sql, bearer, timeout_s=timeout_s, persona_id=persona_id,
            security_sink=security_sink,
        )
        rows = result.get("rows", [])
        if rows:
            row = rows[0]
            if isinstance(row, dict):
                for v in row.values():
                    if v is None:
                        continue
                    try:
                        return kpi_number(v)
                    except (TypeError, ValueError):
                        continue
                return None  # all values were None
            elif isinstance(row, (list, tuple)) and row:
                return kpi_number(row[0]) if row[0] is not None else None
        cells = result.get("cells", [])
        if cells:
            cell = cells[0]
            if isinstance(cell, dict):
                return kpi_number(cell.get("value", 0))
            return kpi_number(cell) if cell is not None else None
    except _SourceQueryError as exc:
        return exc
    except Exception as exc:
        # Bug-8487: detect the router's "Model is not deployed" refusal so
        # callers can surface a clear message instead of a generic failure.
        if _is_model_not_deployed_error(exc):
            log.info(
                "KPI evaluation failed — model not deployed: %.200s",
                expression,
            )
            return _MODEL_NOT_DEPLOYED
        log.warning(
            "KPI SQL evaluation failed — expression: %.200s | SQL: %.400s | error: %s",
            expression, sql, exc,
        )
        return _EVALUATION_ERROR
    return None


def _validate_prior_period_target(definition: dict, *, current: KPI | None = None) -> None:
    def field(name: str):
        return definition.get(name, getattr(current, name, None))

    if field("target_type") != "prior_period":
        return
    target = _kpi_target_expression(current, definition)
    if not target:
        return
    try:
        route = classify_period_expression(parse_kpi_expression(target))
    except (KPIExpressionError, KPIUnsupportedPriorPeriodError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if route == "python" and _requires_sql_reduction(
        at_grain=field("at_grain"),
        non_additive_agg=field("non_additive_agg"),
        carry_forward=field("carry_forward"),
        inner_agg=field("inner_agg"),
        outer_agg=field("outer_agg"),
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "The prior-period target cannot apply the selected aggregation settings "
                "to a period calculation inside another expression. "
                "Use a single period calculation inside prior_period() and remove the surrounding expression."
            ),
        )


def _build_prior_period_target(expression: str, grain: str | None) -> str:
    # Allow-list the grain: it is interpolated into the DSL string, so an
    # arbitrary/free-form target_period (API-created KPIs are not constrained by
    # the wizard) could otherwise inject quotes or an unknown grain that makes
    # the synthesized target silently unparseable. Fall back to a safe default.
    if grain not in _TI_INTERVAL_MAP:
        grain = "month"
    return f'prior_period({expression}, "{grain}")'


def _saved_target_expression(kpi: KPI) -> str | None:
    return saved_target_expression(getattr(kpi, "target_type", None), getattr(kpi, "target_expression", None))


def _kpi_target_expression(kpi: KPI | None, changes: dict | None = None) -> str | None:
    """Resolve the authored target or derive the prior-period value from the definition."""
    changes = changes or {}

    def field(name):
        return changes.get(name, getattr(kpi, name, None))

    target_type = field("target_type")
    if authored := saved_target_expression(target_type, field("target_expression")):
        return authored
    expression = field("expression")
    if target_type != "prior_period" or not expression:
        return None
    canonical = canonical_guided_period_formula(expression, field("business_definition"))
    return _build_prior_period_target(
        canonical.get("expression", expression), field("target_period") or field("trend_period"),
    )


def _kpi_target_measure_id(kpi: KPI) -> UUID | None:
    return getattr(kpi, "target_measure_id", None) if getattr(kpi, "target_type", None) == "measure" else None


async def _kpi_currency(db, model, format_token: str | None) -> str | None:
    """The model's currency for a KPI shown as money, else None.

    Bug-10665: read through the models API's resolver (model -> project ->
    default) only when the format shows money, so other KPIs read nothing.
    """
    if model is None or format_token not in CURRENCY_FORMAT_TOKENS:
        return None
    from src.api.models import _display_currency
    return await _display_currency(db, model)


async def _build_evaluation_context(
    kpi: KPI,
    db,
    model_id: UUID,
    *,
    model=None,
) -> EvaluationContext:
    """Build an EvaluationContext from a KPI ORM object.

    *model* is passed by the evaluation paths that format the result, so a
    money KPI carries the model's currency.
    """
    # Resolve target value -- static targets use the stored value;
    # measure-based targets are resolved live in the evaluate endpoint
    # via _get_measure_value, so we leave target_val as None here.
    target_val: Decimal | float | None = None
    if kpi.target_type == "static":
        target_val = Decimal(str(kpi.target_value)) if kpi.target_value is not None else None

    return EvaluationContext(
        kpi_id=kpi.id,
        kpi_name=kpi.name,
        expression=kpi.expression,
        kpi_type=kpi.kpi_type,
        target_type=kpi.target_type,
        target_value=target_val,
        target_measure_id=_kpi_target_measure_id(kpi),
        # Bug-6251: a prior_period target is carried as its prior_period(...)
        # expression; synthesize it when the client stored none so the Python
        # fallback pipeline (_resolve_target) resolves it via the provider's TI
        # hook instead of returning None.
        target_expression=_kpi_target_expression(kpi),
        direction=kpi.direction,
        presentation_type=kpi.presentation_type,
        presentation_meta=kpi.presentation_meta,
        calc_agg_mode=kpi.calc_agg_mode,
        trend_period=kpi.trend_period,
        trend_threshold=float(kpi.trend_threshold),
        format_token=kpi.format_token,
        format_custom=kpi.format_custom,
        unit_label=kpi.unit_label,
        null_display_value=kpi.null_display_value,
        currency=await _kpi_currency(db, model, kpi.format_token),
    )


def _calendar_type_from_fiscal_month(month: int | None) -> str:
    return "standard" if month in (None, 1) else "fiscal"


async def _resolve_time_column(
    db, dimension_id: UUID | str | None, model_id: UUID, served: ServedSemanticRows | None = None,
) -> str | None:
    """Resolve the time column name from the KPI's time_dimension_id.

    Bug-10266: a served definition resolves it among the deployed dimensions
    (already model-scoped); a draft evaluation reads the live dimension.
    """
    if not dimension_id:
        return None
    try:
        dimension_id = UUID(str(dimension_id))
    except ValueError:
        return None
    if served is not None:
        for dim in served.dimensions:
            if str(dim.id) == str(dimension_id) and _is_time_dimension(dim):
                return dim.name
        return None
    dim = await load_scoped_record(db, Dimension, dimension_id, model_id=model_id)
    if dim and _is_time_dimension(dim):
        return dim.name
    return None


_GUIDED_TIME_DIMENSION_CONFLICT = "Select the same date dimension for the KPI time window and calculation."
_GUIDED_DATE_DIMENSION_REQUIRED = "Select an available dimension marked as a time dimension."


async def _validate_kpi_edit_time_dimension_ref(
    db, project_id: UUID, model_id: UUID, dimension_id: UUID | None,
) -> None:
    await ensure_ref_in_model(
        db, Dimension, ref_id=dimension_id, model_id=model_id,
        project_id=project_id, field_name="time_dimension_id", noun="a dimension",
    )


def _calculation_time_dimension_id(
    definition: dict | None, dimension_id: UUID | None,
) -> UUID | None:
    raw_window_id = time_window_dimension_id(definition) if isinstance(definition, dict) else None
    if raw_window_id is None:
        return dimension_id
    try:
        window_id = UUID(raw_window_id)
    except ValueError as exc:
        raise KPIUnsupportedCalendarError("Select a valid date dimension for the KPI time window.") from exc
    if dimension_id is not None and UUID(str(dimension_id)) != window_id:
        raise KPIUnsupportedCalendarError(_GUIDED_TIME_DIMENSION_CONFLICT)
    return window_id


def _validate_calculation_time_dimension(
    definition: dict | None, dimension_id: UUID | None,
) -> UUID | None:
    try:
        return _calculation_time_dimension_id(definition, dimension_id)
    except KPIUnsupportedCalendarError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _time_dimension_calendar(
    db, model, dimension_id, served, draft_preview,
    *, require_time_dimension: bool = False,
) -> tuple[str, int | None] | None:
    if model is None or dimension_id is None:
        return None
    if served is None:
        try:
            dimension_id = UUID(str(dimension_id))
        except ValueError:
            dimension = None
        else:
            dimension = await load_scoped_record(db, Dimension, dimension_id, model_id=model.id)
    else:
        dimension = next((d for d in served.dimensions if str(d.id) == str(dimension_id)), None)
    if require_time_dimension and (dimension is None or not _is_time_dimension(dimension)):
        raise KPIUnsupportedCalendarError(_GUIDED_DATE_DIMENSION_REQUIRED)
    if dimension is not None:
        return await resolve_kpi_reduction_calendar(db, model, dimension, draft_preview=draft_preview)
    return None


async def _kpi_calendars(
    db, model, definition, served, draft_preview, *, calculation_dimension_id=None,
) -> dict[str, tuple[str, int | None]]:
    """Resolve the calendar of the calculation date and any guided filter dates.

    A date without a declared calendar takes the model's fiscal-year start
    from the same model version as the KPI, for formula and guided KPIs alike.
    """
    if model is None:
        return {}
    definition = definition if isinstance(definition, dict) else {}
    relative_ids = relative_filter_dimension_ids(definition)
    dimension_ids = relative_ids.copy()
    if calculation_dimension_id:
        dimension_ids.add(str(calculation_dimension_id))
    # A visibility probe can still need both original operands when it
    # checks a conflicting legacy definition before evaluation refuses it.
    if window_dimension_id := time_window_dimension_id(definition):
        dimension_ids.add(window_dimension_id)

    calendars = {}
    fallback = None
    for dimension_id in dimension_ids:
        calendar = await _time_dimension_calendar(
            db, model, dimension_id, served, draft_preview,
            require_time_dimension=dimension_id in relative_ids,
        )
        if calendar is None:
            if fallback is None:
                month = await resolve_kpi_model_fiscal_month(db, model, draft_preview=draft_preview)
                fallback = (_calendar_type_from_fiscal_month(month), month)
            calendar = fallback
        calendars[dimension_id] = calendar
    return calendars


def _build_ti_evaluator(
    model_id: UUID,
    model_slug: str,
    bearer: str,
    measure_map: dict[str, Measure],
    *,
    time_column: str | None,
    calc_agg_mode: str = "automatic",
    fiscal_year_start_month: int | None = None,
    calendar_type: str | None = None,
    filter_where_clause: str | None = None,
    time_window_start_sql: str | None = None,
    time_window_end_sql: str | None = None,
    time_window_end_inclusive: bool = False,
    persona_id: str | None = None,
    sql_sink: list[str] | None = None,
    timeout_s: float | None = None,
    security_sink: set[str] | None = None,
    source_time: KpiSourceTime | None = None,
    _time_context=None,
):
    """Build the provider hook that resolves a time-intelligence AST subtree
    via decomposed query-router queries (Python pipeline path for nested TI).

    Bug-8570 caller audit: ``_evaluate_ti_decomposed`` now also applies the KPI's
    semi-additive reduction (``at_grain`` / ``non_additive_agg``). This caller
    deliberately passes neither, because it is ONLY reachable through
    ``_python_fallback``, which returns ``_GUARD_REFUSED`` — never
    ``_COMPILER_UNSUPPORTED`` — whenever a reduction was requested. The Python
    pipeline cannot apply a reduction OUTSIDE the TI subtree either, so a
    reduction-carrying KPI must not reach this hook at all; passing the fields
    here would be unreachable code that suggested otherwise.
    """

    time_context = _time_context or active_time_context()

    async def evaluate_time_intelligence(node) -> float | None:
        try:
            decomp = resolve_ti_decomposition(node)
        except KPIUnsupportedPriorPeriodError as exc:
            if _kpi_dry_run_sql.get() is None:
                raise KpiEvaluationError(str(exc)) from exc
            return None
        if decomp is None or not time_column:
            # A binding proof collects SQL without computing a value.
            if _kpi_dry_run_sql.get() is not None:
                return None
            # A comparison that cannot be computed is a failure. Absence would
            # let coalesce or div replace it with a plausible number.
            function = getattr(node, "name", type(node).__name__)
            raise KpiEvaluationError(
                f"The time comparison {function}() needs a time dimension" if not time_column
                else f"The time comparison {function}() cannot be computed for this expression"
            )
        try:
            return await _evaluate_ti_decomposed(
                decomp.base_expression, model_id, model_slug, bearer, measure_map,
                ti_type=decomp.ti_type,
                ti_grain=decomp.ti_grain,
                ti_n_periods=decomp.ti_n_periods,
                time_column=time_column,
                time_window_start_sql=time_window_start_sql,
                time_window_end_sql=time_window_end_sql,
                time_window_end_inclusive=time_window_end_inclusive,
                filter_where_clause=filter_where_clause,
                persona_id=persona_id,
                calc_agg_mode=calc_agg_mode,
                fiscal_year_start_month=fiscal_year_start_month,
                calendar_type=calendar_type,
                use_bound_calendar=calendar_type is not None,
                sql_sink=sql_sink,
                timeout_s=timeout_s,
                security_sink=security_sink,
                prior_grain=decomp.prior_grain,
                source_time=source_time,
                _time_context=time_context,
            )
        except KpiArithmeticError:
            # Budget failures are evaluation errors, never missing data that a
            # coalesce/div fallback may replace with a plausible number.
            raise
        except Exception as exc:
            _raise_if_model_not_deployed(exc)
            log.warning(
                "Decomposed TI evaluation of nested subtree failed: %s", exc,
            )
            # Bug-12983: a failed computation cannot become coalesce's
            # successful fallback. The pipeline owns the error response.
            raise KpiEvaluationError(str(exc)) from exc

    return evaluate_time_intelligence


def _build_measure_provider(
    model_id: UUID,
    model_slug: str,
    bearer: str,
    measure_map: dict[str, Measure],
    kpi_value_cache: dict[str, float | None] | None = None,
    kpi_value_security_rules: dict[str, set[str]] | None = None,
    measure_value_cache: dict[str, float | None] | None = None,
    persona_id: str | None = None,
    ti_evaluator=None,
    security_sink: set[str] | None = None,
    where_clause: str | None = None,
) -> MeasureValueProvider:
    """Build a MeasureValueProvider that resolves measures via the query-router.

    If *kpi_value_security_rules* is provided, restriction metadata follows
    each cached ``kpi()`` value into the KPI that consumes it. If
    *measure_value_cache* is provided, values are served from it (batch
    pre-fetched for the expression's scope) instead of issuing individual
    query-router calls. *ti_evaluator* (from _build_ti_evaluator) resolves
    time-intelligence subtrees in the Python pipeline via decomposed router
    queries. Bug-8575: *where_clause* is
    threaded through to on-miss individual ``_get_measure_value`` calls so the
    fallback answers the same filtered question as the SQL path.

    Bug-8682: the slice is read from ``provider.measure_where_clause`` at CALL
    time rather than captured at construction, because all five
    ``_evaluate_single_kpi`` call sites build the provider BEFORE the per-KPI
    business-definition WHERE has been resolved. ``_evaluate_single_kpi`` sets
    the attribute as soon as it knows the scope; callers that already know it
    keep passing *where_clause* and get exactly the same behaviour.
    """
    provider = MeasureValueProvider(measure_where_clause=where_clause)

    async def get_measure_value(name: str) -> float | None:
        if (
            measure_value_cache is not None and name in measure_value_cache
            and provider.measure_where_clause == where_clause
        ):
            return measure_value_cache[name]
        m = measure_map.get(name)
        agg = default_aggregation(m) if m else "sum"
        try:
            return await _get_measure_value(
                model_id, name, bearer, model_slug, agg, persona_id=persona_id,
                where_clause=provider.measure_where_clause,
                security_sink=security_sink,
            )
        except _SourceQueryError as exc:
            raise KpiEvaluationError(exc.label) from exc
        except Exception as exc:
            _raise_if_model_not_deployed(exc)
            raise KpiEvaluationError("Measure query failed") from exc

    async def get_kpi_value(name: str) -> float | None:
        if kpi_value_cache is None:
            return None
        if security_sink is not None and kpi_value_security_rules:
            security_sink.update(kpi_value_security_rules.get(name, set()))
        return kpi_value_cache.get(name)

    async def compare_text(left: str, op: str, right: str) -> bool | None:
        # Text equality and order belong to the source database, so the
        # comparison runs as the compiled conditional it is, over the same
        # persona and slice as the measures, through the governed router.
        condition = f"{text_literal_source(left)} {op} {text_literal_source(right)}"
        result = await _evaluate_expression_via_sql(
            f"if_then_else({condition}, literal(1), literal(0))",
            model_id, model_slug, bearer, measure_map,
            EvaluationContext(kpi_id=uuid4(), kpi_name="text comparison"),
            persona_id=persona_id, where_clause=provider.measure_where_clause,
            security_sink=security_sink,
        )
        if isinstance(result, _SourceQueryError):
            raise KpiEvaluationError(result.label)
        if result is _MODEL_NOT_DEPLOYED:
            raise _ModelNotDeployedError(_MODEL_NOT_DEPLOYED_LABEL)
        if result is None or isinstance(result, (Decimal, int, float)):
            return None if result is None else result == 1
        raise KpiEvaluationError("The text comparison could not be evaluated")

    provider.get_measure_value = get_measure_value
    provider.get_kpi_value = get_kpi_value if kpi_value_cache is not None else None
    provider.evaluate_time_intelligence = ti_evaluator
    provider.compare_text = compare_text
    return provider


_PYTHON_FALLBACK_REASON = (
    "The SQL compiler could not evaluate this expression (time intelligence or "
    "KPI references), so the model-service Python evaluator produced the value."
)


def _result_to_response(
    result,
    *,
    evaluation_path: str = "python",
    fallback_reason: str | None = _PYTHON_FALLBACK_REASON,
) -> KPIEvaluateResponse:
    """Convert an EvaluationResult to a Pydantic response.

    Bug-5922: includes ``status_position`` and ``status_bands`` so the
    Python fallback path returns the same authoritative visual scale fields
    as the normal SQL evaluation path.

    F-017-09: every caller of this converter is a Python-evaluator fallback
    (the SQL compiler returned _COMPILER_UNSUPPORTED), so the response is marked
    ``evaluation_path="python"`` with a human-readable ``fallback_reason``. The
    SQL success path builds its response through ``_finalize_kpi_response`` /
    direct construction, which default to ``evaluation_path="sql"``.
    """
    return KPIEvaluateResponse(
        evaluation_path=evaluation_path,
        fallback_reason=fallback_reason,
        kpi_id=result.kpi_id,
        evaluation_failed=result.error is not None,
        evaluation_failure_reason=(result.status_label or result.error) if result.error is not None else None,
        evaluated_at=datetime.now(timezone.utc),
        value=result.value,
        value_str=result.value_str,
        target=result.target,
        status=result.status,
        status_label=result.status_label,
        status_color=result.status_color,
        status_position=result.status_position,
        status_score=result.status_score,
        status_saturation=result.status_saturation,
        status_bands=result.status_bands,
        status_scale_exponent=result.status_scale_exponent,
        trend=result.trend,
        trend_label=result.trend_label,
        trend_pct=result.trend_pct,
        trend_pct_normalised=result.trend_pct_normalised,  # Bug-7238
        formatted_value=result.formatted_value,
        formatted_target=result.formatted_target,
        formatted_variance=result.formatted_variance,
        formatted_percentage_variance=result.formatted_percentage_variance,
        evaluation_ms=result.evaluation_ms,
        goal=result.goal,
        formatted_goal=result.formatted_goal,
    )


_PEER_PROJECTION_FAILED_LABEL = "Percentile scoring requires a groupable KPI expression"
_PEER_QUERY_FAILED_LABEL = "Percentile peer query failed"


async def _resolve_peer_values(
    expression: str | None,
    meta: dict,
    model_id: UUID,
    model_slug: str,
    bearer: str,
    persona_id: str | None,
    measure_map: dict[str, Measure] | None = None,
    security_sink: set[str] | None = None,
    *,
    calc_agg_mode: str = "automatic",
    where_clause: str | None = None,
    filter_predicates: list[str] | None = None,
    time_window_where: str | None = None,
    value_leg: dict | None = None,
) -> list[float] | None:
    """Evaluate the scalar KPI expression once per peer through the router."""
    from src.kpi_compiler import split_dimension_filter

    peer_dim = meta.get("peer_dimension")
    if peer_dim is None:
        return None
    if not isinstance(peer_dim, str) or not peer_dim.strip():
        raise KpiEvaluationError(_PEER_PROJECTION_FAILED_LABEL)
    value_leg = value_leg or {}
    guided_formula = value_leg.get("guided_formula_expression")
    uses_guided_shape = guided_formula is None or same_kpi_expression(expression, guided_formula)
    if (
        not expression
        or value_leg.get("at_grain") or value_leg.get("non_additive_agg") or value_leg.get("carry_forward")
        or (value_leg.get("inner_agg") and value_leg.get("outer_agg"))
        or (uses_guided_shape and (value_leg.get("ti_type") or value_leg.get("share_type")))
        or expression_has_time_intelligence(expression)
    ):
        raise KpiEvaluationError(_PEER_PROJECTION_FAILED_LABEL)

    try:
        compiled = compile_expression(
            expression,
            CompilerContext(
                model_slug=model_slug,
                calc_agg_mode=calc_agg_mode,
                outer_agg=value_leg.get("outer_agg"),
                measure_aggs={name: default_aggregation(m) for name, m in (measure_map or {}).items()},
            ),
        )
    except ValueError as exc:
        raise KpiEvaluationError(_PEER_PROJECTION_FAILED_LABEL) from exc
    if compiled.kpi_names or compiled.has_ungrouped_window:
        raise KpiEvaluationError(_PEER_PROJECTION_FAILED_LABEL)

    dim_col = _safe_ident(peer_dim)
    # The period bound on the peer dimension remains even when its member
    # filter is removed.
    filter_where = where_clause if not time_window_where else None
    peer_filter, _ = split_dimension_filter(filter_where, dim_col, filter_predicates)
    peer_where = " AND ".join(part for part in (peer_filter, time_window_where) if part)
    sql = f"SELECT {dim_col}, {compiled.select_expr} AS value FROM {_safe_ident(model_slug)}"
    if peer_where:
        sql += f" WHERE {peer_where}"
    sql += f" GROUP BY {dim_col}"
    if (sql_sink := value_leg.get("sql_sink")) is not None:
        sql_sink.append(sql)
    try:
        result = await _execute_via_router(
            model_id, sql, bearer, persona_id=persona_id, security_sink=security_sink,
            timeout_s=value_leg.get("timeout_s"),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("KPI peer-value query failed: %s", exc)
        raise KpiEvaluationError(_PEER_QUERY_FAILED_LABEL) from exc
    if result.get("truncated"):
        raise KpiEvaluationError(_PEER_QUERY_FAILED_LABEL)
    values = []
    try:
        for row in result.get("rows") or []:
            cells = list(row.values()) if isinstance(row, dict) else row
            if cells and cells[-1] is not None:
                number = float(cells[-1])
                if not math.isfinite(number):
                    raise ValueError("Non-finite peer value")
                values.append(number)
    except (TypeError, ValueError, OverflowError) as exc:
        raise KpiEvaluationError(_PEER_QUERY_FAILED_LABEL) from exc
    return values or None


# Period-grain keywords accepted for the ad-hoc preview sparkline (F-017-26).
# These are the canonical PostgreSQL DATE_TRUNC field names; the single
# downstream sqlglot transpile point renders the right dialect per connector.
_ADHOC_TREND_GRAINS = {"day", "week", "month", "quarter", "year"}


async def _build_adhoc_trend_series(
    expression: str,
    model_id: UUID,
    model_slug: str,
    bearer: str,
    measure_map: dict[str, "Measure"],
    ctx,
    *,
    time_column: str | None,
    trend_period: str | None,
    filter_where_clause: str | None,
    n_periods: int,
    calendar_type: str | None = None,
    fiscal_year_start_month: int | None = None,
    use_bound_calendar: bool = False,
    time_where_clause: str | None = None,
    persona_id: str | None = None,
    at_grain: str | None = None,
    non_additive_agg: str | None = None,
    carry_forward: bool = False,
    inner_agg: str | None = None,
    inner_grain: str | None = None,
    outer_agg: str | None = None,
    sql_sink: list[str] | None = None,
    timeout_s: float | None = None,
    security_sink: set[str] | None = None,
) -> list[KPITrendPoint] | None:
    """Compute a real per-period sparkline for the ad-hoc preview (F-017-26).

    An unsaved KPI has no snapshots, so the saved-path sparkline (which reads
    KPISnapshot rows) is always empty in preview. Spec 11.6/15.2.1 promises a
    live sparkline. This issues ONE grouped time-series query through the
    query-router gateway:

        SELECT DATE_TRUNC('<grain>', <time_col>) AS period,
               <compiled-value-expr> AS value
        FROM "<slug>" [WHERE <filters>]
        GROUP BY 1 ORDER BY 1 DESC LIMIT <n>

    The value expression is the KPI's own compiled select expression, so a
    ratio / multi-measure formula produces the same number per period that the
    scalar evaluation produces overall — no second formula to drift.

    Returns ``None`` (honest No-Data, never a wrong number) when there is no
    time dimension, the grain is unrecognised, the expression cannot be
    compiled to a single grouped SELECT (time-intelligence / KPI cross-refs),
    a semi-additive reduction is requested (Bug-8570 — see below), or the query
    fails. All execution flows through the gateway.
    """
    if not time_column:
        return None
    # The trend describes the same scoped rows as the headline value.
    filter_where_clause = " AND ".join(
        f"({clause})" for clause in (filter_where_clause, time_where_clause) if clause
    ) or None

    # Bug-8570 [wrong numbers]: this builder emits ONE grouped SELECT per
    # period. A semi-additive KPI needs a per-period REDUCTION (the closing /
    # average value inside each bucket) before the per-period value exists, and
    # for first/last that needs a window function the query-router cannot bind.
    # Rendering the un-reduced per-period SUM would draw a sparkline that
    # contradicts the scalar the same KPI serves — the sum of every day's
    # balance next to the closing balance. No sparkline is honest; a wrong one
    # is not.
    #
    # L7B-01: ``carry_forward`` belongs in this gate for the same reason and was
    # missing from it. Since the compiler routes a carry-forward-only KPI
    # through the bucketed builder (Bug-9482), the preview SCALAR for that shape
    # is a per-bucket reduction while this builder would draw un-reduced
    # per-period sums beside it — the same contradiction, arrived at from the
    # third field of the same reduction instead of the first two.
    #
    # A reduction KPI is therefore evaluated once per period with the KPI's own
    # compiled reduction (_reduced_adhoc_trend_series). Carry-forward fills a
    # gap from the period before, which a per-period evaluation cannot see, so
    # it keeps no series.
    if carry_forward:
        log.info(
            "Ad-hoc sparkline skipped: carry-forward fills across periods, so "
            "a per-period evaluation would not match the KPI value"
        )
        return None
    grain = (trend_period or "month").lower()
    if grain not in _ADHOC_TREND_GRAINS:
        return None
    if non_additive_agg or at_grain or inner_agg or outer_agg:
        if expression_has_time_intelligence(expression):
            return None
        return await _reduced_adhoc_trend_series(
            expression, model_id, model_slug, bearer, measure_map, ctx,
            time_column=time_column, grain=grain,
            calendar_type=calendar_type, fiscal_year_start_month=fiscal_year_start_month,
            use_bound_calendar=use_bound_calendar,
            filter_where_clause=filter_where_clause, n_periods=n_periods,
            persona_id=persona_id, at_grain=at_grain,
            non_additive_agg=non_additive_agg, inner_agg=inner_agg,
            inner_grain=inner_grain, outer_agg=outer_agg, sql_sink=sql_sink,
            timeout_s=timeout_s, security_sink=security_sink,
        )
    # A time-intelligence or KPI-reference expression cannot be rendered as a
    # single GROUP BY select; the per-period number would be wrong. Skip.
    if expression_has_time_intelligence(expression):
        return None

    from src.kpi_compiler import CompilerContext, compile_expression

    measure_aggs = {
        name: default_aggregation(m) for name, m in measure_map.items()
    }
    try:
        compiled = compile_expression(
            expression,
            CompilerContext(
                model_slug=model_slug,
                calc_agg_mode=getattr(ctx, "calc_agg_mode", "automatic"),
                default_agg="sum",
                measure_aggs=measure_aggs,
            ),
        )
        value_expr = compiled.select_expr
    except Exception as exc:  # noqa: BLE001 — preview is best-effort
        log.debug("Ad-hoc trend series compile failed: %s", exc)
        return None

    n = max(2, min(int(n_periods or 12), 60))
    time_col = _safe_ident(time_column)
    model = _safe_ident(model_slug)
    try:
        period_expr = calendar_period_start_sql(
            grain, time_col,
            calendar_type=calendar_type if use_bound_calendar else None,
            fiscal_year_start_month=fiscal_year_start_month if use_bound_calendar else None,
        )
    except KPIUnsupportedCalendarError as exc:
        log.info("Ad-hoc sparkline unavailable: %s", exc)
        return None
    where = f" WHERE {filter_where_clause}" if filter_where_clause else ""
    sql = (
        f"SELECT {period_expr} AS period, {value_expr} AS value "
        f"FROM {model}{where} "
        f"GROUP BY {period_expr} ORDER BY {period_expr} DESC LIMIT {n}"
    )
    if sql_sink is not None:
        sql_sink.append(sql)
    try:
        async with _period_sem:
            result = await _execute_via_router(
                model_id, sql, bearer, timeout_s=timeout_s, persona_id=persona_id,
                security_sink=security_sink,
            )
    except Exception as exc:  # noqa: BLE001
        # Bug-5340: keep the honest No-Data fallback (never surface a wrong
        # number or a 500 to the preview), but log at WARNING so a swallowed
        # router/source error — e.g. an un-transpiled passthrough query against
        # a non-PG source — is observable rather than silently rendering an
        # empty sparkline.
        log.warning("Ad-hoc trend series query failed (sparkline empty): %s", exc)
        return None

    rows = result.get("rows", []) or []
    points: list[KPITrendPoint] = []
    for row in rows:
        if isinstance(row, dict):
            period = row.get("period")
            value = row.get("value")
        elif isinstance(row, (list, tuple)) and len(row) >= 2:
            period, value = row[0], row[1]
        else:
            continue
        try:
            fval = float(value) if value is not None else None
        except (TypeError, ValueError):
            fval = None
        points.append(KPITrendPoint(
            period=str(period) if period is not None else "",
            value=fval,
        ))
    # Query returned newest-first for a bounded LIMIT; chart wants oldest-first.
    points.reverse()
    # A guided window can contain exactly one complete bucket. Return its
    # total so callers can use it even when they need two points to draw a line.
    if not points or (len(points) == 1 and not use_bound_calendar):
        return None
    return points


_PERIOD_LITERAL = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?)?(?P<tz>Z|[+-]\d{2}(?::?\d{2})?)?$"
)


def _period_literal_sql(value: object) -> str | None:
    """SQL literal for a period value the router returned, or None when it is
    not a plain date/timestamp (nothing else is ever interpolated)."""
    text_value = str(value).strip()
    match = _PERIOD_LITERAL.match(text_value)
    if match is None:
        return None
    sql_type = "TIMESTAMPTZ" if match.group("tz") else "TIMESTAMP"
    return f"CAST('{text_value.replace('T', ' ')}' AS {sql_type})"


async def _reduced_adhoc_trend_series(
    expression: str,
    model_id: UUID,
    model_slug: str,
    bearer: str,
    measure_map: dict[str, "Measure"],
    ctx,
    *,
    time_column: str,
    grain: str,
    calendar_type: str | None,
    fiscal_year_start_month: int | None,
    use_bound_calendar: bool,
    filter_where_clause: str | None,
    n_periods: int,
    persona_id: str | None,
    at_grain: str | None,
    non_additive_agg: str | None,
    inner_agg: str | None,
    inner_grain: str | None,
    outer_agg: str | None,
    sql_sink: list[str] | None,
    timeout_s: float | None,
    security_sink: set[str] | None,
) -> list[KPITrendPoint] | None:
    """Sparkline for a KPI with a semi-additive or aggregate-of-aggregate
    reduction (Bug-9479).

    One query lists the latest periods that hold data; then the KPI's own
    compiled reduction (the same ``compile_expression`` path as its value) runs
    once per period, restricted to that period. Each point is therefore the
    KPI's value for that period: within a period, members are totalled per
    date first and the period rule applied after (constitution 1.9). Every
    query goes through the query router under the caller's persona.
    """
    from src.kpi_compiler import CompilerContext, compile_expression

    if timeout_s is None:
        timeout_s = source_query_wait_seconds()
    deadline = asyncio.get_running_loop().time() + timeout_s
    n = max(2, min(int(n_periods or 12), 60))
    time_col = _safe_ident(time_column)
    try:
        period_expr = (
            calendar_period_start_sql(
                grain, time_col, calendar_type=calendar_type,
                fiscal_year_start_month=fiscal_year_start_month,
            )
            if use_bound_calendar or at_grain or non_additive_agg else f"DATE_TRUNC('{grain}', {time_col})"
        )
    except KPIUnsupportedCalendarError as exc:
        log.info("Ad-hoc reduced sparkline unavailable: %s", exc)
        return None
    where = f"{time_col} IS NOT NULL"
    if filter_where_clause:
        where += f" AND ({filter_where_clause})"
    periods_sql = (
        f"SELECT {period_expr} AS period FROM {_safe_ident(model_slug)} WHERE {where} "
        f"GROUP BY {period_expr} ORDER BY {period_expr} DESC LIMIT {n}"
    )
    if sql_sink is not None:
        sql_sink.append(periods_sql)
    try:
        async with asyncio.timeout_at(deadline), _period_sem:
            listed = await _execute_via_router(
                model_id, periods_sql, bearer, timeout_s=timeout_s,
                persona_id=persona_id, security_sink=security_sink,
            )
    except Exception as exc:  # noqa: BLE001 - preview is best-effort
        log.warning("Ad-hoc reduced sparkline period list failed: %s", exc)
        return None
    periods = []
    for row in reversed(listed.get("rows", []) or []):
        period = row.get("period") if isinstance(row, dict) else (row[0] if row else None)
        literal = _period_literal_sql(period) if period is not None else None
        if literal is None:
            return None
        periods.append((period, literal))
    if not periods or (len(periods) == 1 and not use_bound_calendar):
        return None

    measure_aggs = {name: default_aggregation(m) for name, m in measure_map.items()}

    async def _point(period: object, literal: str) -> KPITrendPoint:
        in_period = f"{period_expr} = {literal}"
        compiled = compile_expression(
            expression,
            CompilerContext(
                model_slug=model_slug,
                calc_agg_mode=getattr(ctx, "calc_agg_mode", "automatic"),
                default_agg="sum",
                measure_aggs=measure_aggs,
                time_column=time_column,
                calendar_type=calendar_type,
                fiscal_year_start_month=fiscal_year_start_month,
                use_bound_calendar=use_bound_calendar,
                at_grain=at_grain,
                non_additive_agg=non_additive_agg,
                inner_agg=inner_agg,
                inner_grain=inner_grain,
                outer_agg=outer_agg,
                filter_where_clause=(
                    f"{filter_where_clause} AND {in_period}" if filter_where_clause else in_period
                ),
            ),
        )
        if sql_sink is not None:
            sql_sink.append(compiled.sql)
        async with _period_sem:
            result = await _execute_via_router(
                model_id, compiled.sql, bearer, timeout_s=timeout_s,
                persona_id=persona_id, security_sink=security_sink,
            )
        rows = result.get("rows", []) or []
        value = None
        if rows:
            first = rows[0]
            value = first.get("value") if isinstance(first, dict) else first[0]
        return KPITrendPoint(
            period=str(period),
            value=float(value) if value is not None else None,
        )

    tasks = [asyncio.create_task(_point(p, lit)) for p, lit in periods]
    try:
        async with asyncio.timeout_at(deadline):
            return list(await asyncio.gather(*tasks))
    except Exception as exc:  # noqa: BLE001 - honest No-Data, never a wrong number
        log.warning("Ad-hoc reduced sparkline failed (sparkline empty): %s", exc)
        return None
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


_KPI_SCORING_HISTORY_LIMIT = 12


async def _select_prior_snapshot_value(
    db: AsyncSession, kpi_id: UUID, trend_period: str | None, now: datetime,
) -> Decimal | None:
    """Find the closest valued observation to the calendar comparison date."""
    grain = (trend_period or "").lower()
    snapshots = select(KPISnapshot.value).where(
        KPISnapshot.kpi_id == kpi_id,
        KPISnapshot.value.is_not(None),
        KPISnapshot.snapshot_at < now,
    )
    if grain not in ("day", "week", "month", "quarter", "year"):
        return await db.scalar(snapshots.order_by(KPISnapshot.snapshot_at.desc()).limit(1))

    target_day = prior_period_date(now.date(), grain) if grain != "day" else now.date() - timedelta(days=1)
    target_at = datetime.combine(target_day, now.timetz())
    # Allow reasonable drift in run times while excluding observations far
    # from the requested period, including the latest few daily snapshots.
    tolerance = min((now - target_at) / 4, timedelta(days=7))
    distance = sa_func.abs(sa_func.extract("epoch", KPISnapshot.snapshot_at - target_at))
    return await db.scalar(
        snapshots.where(KPISnapshot.snapshot_at.between(target_at - tolerance, target_at + tolerance))
        .order_by(distance, KPISnapshot.snapshot_at, KPISnapshot.id)
        .limit(1)
    )


async def _load_kpi_evaluation_history(
    db, kpi: KPI, ctx, *, model_id, persona_id, request_filtered: bool,
) -> tuple[Decimal | None, list[KPITrendPoint] | None, list[float]]:
    """Load the calendar comparison, sparkline and statistical observations for a saved KPI."""
    if model_id is None or not await _kpi_history_available(
        db, model_id=model_id, persona_id=persona_id, kpi=kpi,
        request_filtered=request_filtered,
    ):
        return None, None, []
    now = datetime.now(timezone.utc)
    snapshots = (
        await db.execute(
            select(KPISnapshot)
            .where(KPISnapshot.kpi_id == kpi.id)
            .order_by(KPISnapshot.snapshot_at.desc(), KPISnapshot.id)
            .limit(kpi.trend_sparkline_periods or 12)
        )
    ).scalars().all()
    trend_series = [
        KPITrendPoint(period=s.snapshot_at.isoformat(), value=s.value)
        for s in reversed(snapshots)
    ] or None
    prior_value = await _select_prior_snapshot_value(db, kpi.id, ctx.trend_period, now)
    historical_values = []
    if (ctx.presentation_meta or {}).get("evaluation_type") == "z_score":
        historical_values = [
            float(value) for value in await _load_scoring_history(db, kpi.id, now)
        ]
    return prior_value, trend_series, historical_values


async def _load_scoring_history(db, kpi_id: UUID, before: datetime) -> list[Decimal]:
    newest_first = (
        await db.scalars(
            select(KPISnapshot.value)
            .where(
                KPISnapshot.kpi_id == kpi_id,
                KPISnapshot.value.is_not(None),
                KPISnapshot.snapshot_at < before,
            )
            .order_by(KPISnapshot.snapshot_at.desc(), KPISnapshot.id)
            .limit(_KPI_SCORING_HISTORY_LIMIT)
        )
    ).all()
    return list(reversed(newest_first))


async def _evaluate_python_kpi_with_history(
    kpi: KPI, ctx, db, provider, *, model_id, persona_id, request_filtered: bool = False,
) -> KPIEvaluateResponse:
    prior_value, trend_series, historical_values = await _load_kpi_evaluation_history(
        db, kpi, ctx, model_id=model_id, persona_id=persona_id,
        request_filtered=request_filtered,
    )
    result = await run_evaluation_pipeline(
        ctx, provider, prior_value=prior_value, historical_values=historical_values,
    )
    response = _result_to_response(result)
    if not response.evaluation_failed:
        if ctx.target_query_failed:
            _record_evaluation_failure(response, _TARGET_QUERY_FAILED_LABEL)
        elif response.value is not None and (ctx.presentation_meta or {}).get("evaluation_type") == "percentile_rank":
            _record_evaluation_failure(response, _PEER_PROJECTION_FAILED_LABEL)
    response.trend_series = trend_series
    return response


def _kpi_status_fields(ctx, value, target, historical_values, peer_values, *, bands=None) -> dict:
    from src.kpi_threshold import evaluate_threshold

    meta = ctx.presentation_meta or {}
    evaluation_type = meta.get("evaluation_type") or "percentage_of_target"
    if value is not None and not (
        bands or ctx.target_configured or target is not None
        or evaluation_type in ("absolute_value", "z_score", "percentile_rank")
    ):
        return {}
    result = evaluate_threshold(
        value=value, target=target, direction=ctx.direction,
        evaluation_type=evaluation_type, bands=bands,
        historical_values=historical_values, peer_values=peer_values,
        colorblind=bool(meta.get("colorblind", False)),
        target_configured=ctx.target_configured,
    )
    return {
        "status": result.status,
        "status_label": result.status_label,
        "status_color": result.status_color,
        "status_position": result.ratio,
        "status_score": result.score_text,
        "status_saturation": result.saturation,
        "status_bands": serialize_bands(result.bands_used),
        "status_scale_exponent": result.scale_exponent,
    }


async def _finalize_kpi_response(
    kpi: KPI,
    ctx,
    db,
    value: Decimal | float | None,
    target: Decimal | float | None,
    *,
    model_id: UUID | None = None,
    model_slug: str | None = None,
    bearer: str | None = None,
    persona_id: str | None = None,
    measure_map: dict[str, "Measure"] | None = None,
    request_filtered: bool = False,
    where_clause: str | None = None,
    filter_predicates: list[str] | None = None,
    time_window_where: str | None = None,
    failure_reason: str | None = None,
    security_sink: set[str] | None = None,
    value_leg: dict | None = None,
    python_started_ns: int | None = None,
) -> KPIEvaluateResponse:
    """Shared post-score pipeline: threshold → trend → format → response.

    Values from either evaluator receive the same status, trend and formatting.
    """
    from src.kpi_evaluator import _sanitize_float
    from shared.semantic.kpi_formatter import KpiPresentation, format_variance
    from src.kpi_trend import evaluate_trend

    value_str = value_str_if_needed(kpi_number(value, source=False))
    value = _sanitize_float(value)
    target = _sanitize_float(target)
    if failure_reason is None and ctx.target_query_failed:
        failure_reason = _TARGET_QUERY_FAILED_LABEL

    meta = ctx.presentation_meta or {}
    eval_type = meta.get("evaluation_type", "percentage_of_target")
    prior_value, trend_series, historical_values = await _load_kpi_evaluation_history(
        db, kpi, ctx, model_id=model_id, persona_id=persona_id,
        request_filtered=request_filtered,
    )
    peer_values = None
    if eval_type == "percentile_rank" and value is not None and ctx.kpi_type == "composite":
        failure_reason = failure_reason or _PEER_PROJECTION_FAILED_LABEL
    elif eval_type == "percentile_rank" and value is not None and bearer and model_slug:
        try:
            peer_values = await _resolve_peer_values(
                ctx.expression, meta, model_id or kpi.model_id, model_slug, bearer, persona_id,
                measure_map=measure_map, security_sink=security_sink, calc_agg_mode=ctx.calc_agg_mode,
                where_clause=where_clause, filter_predicates=filter_predicates,
                time_window_where=time_window_where, value_leg=value_leg,
            )
        except KpiEvaluationError as exc:
            failure_reason = failure_reason or str(exc)
    status_fields = _kpi_status_fields(
        ctx, value, target, historical_values, peer_values, bands=meta.get("bands"),
    )

    tr = evaluate_trend(
        value, prior_value,
        threshold=ctx.trend_threshold, direction=ctx.direction, target=target,
    )

    currency = getattr(ctx, "currency", None)
    presentation = KpiPresentation(
        ctx.format_token, getattr(ctx, "format_custom", None), ctx.unit_label, currency,
    )
    formatted_value = presentation.render(value, null_display_value=ctx.null_display_value)
    formatted_target = presentation.render(target, null_display_value=ctx.null_display_value)
    abs_var, pct_var = format_variance(
        value, target, format_token=ctx.format_token, direction=ctx.direction, currency=currency,
    )

    python_value = python_started_ns is not None
    response = KPIEvaluateResponse(
        kpi_id=kpi.id,
        evaluation_path="python" if python_value else "sql",
        fallback_reason=_PYTHON_FALLBACK_REASON if python_value else None,
        evaluation_ms=(
            (time.monotonic_ns() - python_started_ns) // 1_000_000
            if python_started_ns is not None else None
        ),
        evaluated_at=datetime.now(timezone.utc),
        value=value,
        value_str=value_str,
        target=target,
        **status_fields,
        trend=tr.trend,
        trend_label=tr.trend_label,
        trend_pct=tr.trend_pct,
        trend_pct_normalised=tr.trend_pct_normalised,  # Bug-7238
        formatted_value=formatted_value,
        formatted_target=formatted_target,
        formatted_variance=abs_var,
        formatted_percentage_variance=pct_var,
        goal=target,
        formatted_goal=formatted_target,
        trend_series=trend_series,
    )
    if failure_reason is not None:
        _record_evaluation_failure(response, failure_reason)
    return response


async def _apply_snapshot_bounds_for_min_max(
    db,
    children,  # list[ChildScore]
    children_kpis,  # list[KPI]
    method: str,
    bound_min: float | None,
    bound_max: float | None,
    *,
    effective_persona_id: str | None,
    request_filtered: bool = False,
) -> None:
    """F-017-09: for a min_max composite with no configured bounds, derive each
    child's normalisation bounds from its trailing snapshots (spec 9.1) so the
    child still scores instead of being silently excluded (-> NULL composite).

    No-op for pct_target, or when explicit bounds are present. Mutates the
    ChildScore objects in place, setting bound_min/bound_max per child.
    """
    if _kpi_transport_scope() or request_filtered or method != "min_max" or bound_min is not None or bound_max is not None:
        return
    by_id = {str(c.id): c for c in children_kpis}
    before = datetime.now(timezone.utc)
    for child in children:
        kpi = by_id.get(str(child.kpi_id))
        if kpi is None:
            continue
        if not await _kpi_history_available(
            db, model_id=kpi.model_id, persona_id=effective_persona_id,
            kpi=kpi, request_filtered=request_filtered,
        ):
            continue
        vals = [
            Decimal(str(value))
            for value in await _load_scoring_history(db, kpi.id, before)
        ]
        # Include the live value so a single-snapshot history still yields a
        # non-degenerate range (the value sits at one bound).
        if child.raw_value is not None:
            vals.append(Decimal(str(child.raw_value)))
        if len(vals) >= 2 and min(vals) != max(vals):
            child.bound_min = min(vals)
            child.bound_max = max(vals)


async def _load_kpi_evaluation_dependencies(
    db, model, bearer: str, kpi_objs: dict[UUID, KPI],
    *,
    served_by_id: dict[UUID, KPI] | None,
    persona_id: str | None,
    require_publication: bool,
    draft_preview: bool,
    reference_names: set[str] | None = None,
    withheld_ids: set[UUID] | None = None,
) -> dict[str, UUID]:
    """Load the transitive closure of both expression legs and composite membership."""
    checked_ids = set(kpi_objs) | (withheld_ids or set())
    checked_names: set[str] = set()
    checked_parents: set[UUID] = set()
    reference_ids: dict[str, UUID] = {}
    deployed_names = None
    if served_by_id is not None:
        deployed_names = {
            kpi.name: kpi for kpi in served_by_id.values()
            if not require_publication or _kpi_published_for_consumption(kpi, model)
        }
    names = set(reference_names or ())
    frontier = list(kpi_objs.values())
    while names or frontier:
        parents = {kpi.id for kpi in frontier if kpi.kpi_type == "composite"} - checked_parents
        for kpi in frontier:
            names.update(_kpi_reference_names(kpi, for_evaluation=True))
        names.difference_update(checked_names)
        checked_names.update(names)
        checked_parents.update(parents)

        referenced = []
        children = []
        if deployed_names is not None:
            referenced = [deployed_names[name] for name in sorted(names) if name in deployed_names]
            if parents:
                children = [kpi for kpi in served_by_id.values() if kpi.parent_kpi_id in parents]
        else:
            if names:
                rows = await db.execute(select(KPI).where(
                    KPI.model_id == model.id, KPI.name.in_(sorted(names)),
                ))
                by_name = {kpi.name: kpi for kpi in rows.scalars().all() if kpi.name in names}
                referenced = list(by_name.values())
            if parents:
                rows = await db.execute(select(KPI).where(
                    KPI.model_id == model.id, KPI.parent_kpi_id.in_(parents),
                    KPI.id.notin_(list(kpi_objs)),
                ))
                children = rows.scalars().all()

        frontier = []
        for kpi in (*referenced, *children):
            if kpi.id in checked_ids:
                continue
            checked_ids.add(kpi.id)
            if require_publication and not _kpi_published_for_consumption(kpi, model):
                continue
            if not await _kpi_visible_for_evaluation(
                kpi, db=db, model=model, persona_id=persona_id, bearer=bearer,
                require_publication=require_publication, draft_preview=draft_preview,
            ):
                continue
            kpi_objs[kpi.id] = kpi
            frontier.append(kpi)
        reference_ids.update((kpi.name, kpi.id) for kpi in referenced if kpi.id in kpi_objs)
        names = set()
    return reference_ids


async def _evaluation_served_kpis(db, model, *, draft_preview: bool) -> dict[UUID, KPI] | None:
    if draft_preview or getattr(model, "deployed_version_id", None) is None:
        return None
    live = (await db.execute(select(KPI).where(KPI.model_id == model.id))).scalars().all()
    try:
        resolved, _ = await resolve_served_kpis(db, model, list(live))
    except KpiSnapshotInvalidError as exc:
        raise HTTPException(
            status_code=409, detail=f"{KpiSnapshotInvalidError.error_code}: {exc}",
        ) from exc
    return {item.kpi.id: item.kpi for item in resolved}


def _build_kpi_evaluation_graph(
    kpi_objs: dict[UUID, KPI], reference_ids: dict[str, UUID] | None = None,
) -> tuple[dict[str, KPINode], dict[str, KPI], dict[UUID, list[KPI]]]:
    children_by_parent: dict[UUID, list[KPI]] = {}
    for k in kpi_objs.values():
        if k.parent_kpi_id is not None:
            children_by_parent.setdefault(k.parent_kpi_id, []).append(k)

    name_to_kpi = {kpi.name: kpi for kpi in kpi_objs.values()}
    if reference_ids is not None:
        name_to_kpi = {
            name: kpi_objs[kpi_id] for name, kpi_id in reference_ids.items()
            if kpi_id in kpi_objs
        }
    # Named references keep the existing name lookup. Each other row with
    # that name needs its own evaluation node. Stored names cannot contain NUL.
    graph_keys = {
        kpi.id: kpi.name if name_to_kpi.get(kpi.name) is kpi else f"{kpi.name}\x00{kpi.id}"
        for kpi in kpi_objs.values()
    }
    # Composite ownership is a value dependency just like kpi(): a
    # composite must finalize after its children and before any KPI that
    # references its score.
    kpi_dicts = [
        {
            "id": k.id,
            "name": graph_keys[k.id],
            "expression": _kpi_evaluated_value_expression(k),
            "target_expression": _kpi_target_expression(k),
        }
        for k in kpi_objs.values()
    ]
    graph = build_graph(kpi_dicts)
    for parent_id, child_kpis in children_by_parent.items():
        parent = kpi_objs.get(parent_id)
        node = graph.get(graph_keys[parent_id]) if parent is not None else None
        if node is None or parent.kpi_type != "composite":
            continue
        node.depends_on = list(dict.fromkeys(
            [*node.depends_on, *(graph_keys[child.id] for child in child_kpis)]
        ))
    return graph, name_to_kpi, children_by_parent


async def _evaluate_kpi_graph(
    db, model, bearer: str, measure_map: dict, kpi_objs: dict[UUID, KPI],
    graph: dict[str, KPINode],
    name_to_kpi: dict[str, KPI],
    children_by_parent: dict[UUID, list[KPI]],
    *,
    effective_persona_id: str | None,
    compiled_request_filters: list[str] | None = None,
    request_filtered: bool = False,
    draft_preview: bool = False,
    served_rows: ServedSemanticRows | None = None,
    cached_responses: dict[UUID, KPIEvaluateResponse] | None = None,
    cache_result=None,
) -> dict[UUID, KPIEvaluateResponse]:
    """Evaluate each admitted KPI once, after its expression and composite dependencies."""
    # Scoring inputs keyed by child ID, including evaluation and governance outcomes.
    eval_cache: dict[str, dict] = {}
    result_map: dict[UUID, KPIEvaluateResponse] = {}

    eval_order, _ = topological_sort(graph)
    # Build all_kpis list for composite children lookup
    all_kpis_for_composite = [
        {
            "id": k.id,
            "name": k.name,
            "parent_kpi_id": k.parent_kpi_id,
            "weight": k.weight,
            "direction": k.direction,
            "target_value": k.target_value,
        }
        for k in kpi_objs.values()
    ]

    async def _finalize_composite(
        kpi: KPI,
        target: KPIEvaluateResponse,
        target_security_rules: set[str],
    ) -> KPIEvaluateResponse:
        children = build_composite_children(str(kpi.id), all_kpis_for_composite, eval_cache)
        method, bound_min, bound_max = get_normalisation_config(kpi.presentation_meta)
        if children:
            await _apply_snapshot_bounds_for_min_max(
                db, children, children_by_parent[kpi.id], method, bound_min, bound_max,
                effective_persona_id=effective_persona_id,
                request_filtered=request_filtered,
            )
        composite_result = evaluate_composite(children, method, bound_min, bound_max)

        # Preserve a target refusal even when all the children can score.
        # The children's row-security verdict still applies to this read.
        merged_rules = set(target_security_rules)
        for child in children_by_parent.get(kpi.id, ()):
            child_response = result_map.get(child.id)
            if child_response is not None:
                merged_rules.update(child_response.security_rules_applied)
        if (
            _KPICalendarRefused.is_target_response(target)
            or target.status_label == _MODEL_NOT_DEPLOYED_LABEL
        ):
            if composite_result.status == COMPOSITE_STATUS_RESTRICTED:
                return _apply_composite_result(target, composite_result, merged_rules)
            return _stamp_row_security_restriction(target, merged_rules)

        ctx = await _build_evaluation_context(kpi, db, model.id, model=model)
        final = await _finalize_kpi_response(
            kpi, ctx, db, composite_result.composite_score, target.target,
            model_id=model.id, persona_id=effective_persona_id,
            request_filtered=request_filtered,
            failure_reason=_child_error_reason(target),
        )
        # Work on a copy: a restricted child may add the deny-all sentinel
        # in _apply_composite_result, but must not be relabelled as target
        # governance in the request-level map.
        return _apply_composite_result(final, composite_result, merged_rules)

    # The graph orders both expression references and composite children.
    # Publish each result to the request's caches only after both kinds of
    # dependency are authoritative. Nodes left out of the order depend on
    # a cycle and cannot be evaluated.
    depths: dict[UUID, int] = {}
    unresolved = graph.keys() - set(eval_order)
    for graph_key in [*eval_order, *sorted(unresolved)]:
        kpi = kpi_objs[graph[graph_key].kpi_id]
        response = cached_responses.get(kpi.id) if cached_responses is not None else None
        error = None
        if graph_key in unresolved:
            error = _COMPOSITE_CYCLE_LABEL
        elif kpi.kpi_type == "composite":
            depths[kpi.id] = 1 + max(
                (depths.get(child.id, 0) for child in children_by_parent.get(kpi.id, ())),
                default=0,
            )
            if depths[kpi.id] > _MAX_COMPOSITE_DEPTH:
                error = _COMPOSITE_DEPTH_LABEL

        if error is not None:
            log.error("KPI dependency evaluation failed for %s: %s", kpi.id, error)
            response = KPIEvaluateResponse(
                kpi_id=kpi.id, evaluation_failed=True, status_label=error, evaluation_failure_reason=error,
            )
        elif response is None:
            kpi_security_rules: set[str] = set()
            kpi_values = {}
            value_failures: list[str] = []
            target_failures: list[str] = []
            value_references = _expression_kpi_references(_kpi_evaluated_value_expression(kpi))
            target_references = _expression_kpi_references(_kpi_target_expression(kpi))
            for ref_name in sorted(value_references | target_references):
                ref = name_to_kpi.get(ref_name)
                referent = result_map.get(ref.id) if ref is not None else None
                if referent is None:
                    continue
                kpi_security_rules.update(referent.security_rules_applied)
                if referent.row_security_restricted:
                    kpi_security_rules.add(ROW_SECURITY_DENY_ALL_RULE_ID)
                elif reason := _child_error_reason(referent):
                    failures = value_failures if ref_name in value_references else target_failures
                    failures.append(reason)
                else:
                    kpi_values[ref_name] = _evaluated_kpi_value(referent)
            response = _dependency_failure_response(kpi.id, value_failures, kpi_security_rules)
            if response is None:
                provider = _build_measure_provider(
                    model.id, model.slug, bearer, measure_map,
                    kpi_value_cache=kpi_values,
                    persona_id=effective_persona_id,
                    security_sink=kpi_security_rules,
                )
                response = await _evaluate_single_kpi(
                    kpi, db, model.id, model.slug, bearer, provider,
                    measure_map=measure_map,
                    persona_id=effective_persona_id,
                    request_filter_predicates=compiled_request_filters,
                    security_sink=kpi_security_rules,
                    model=model,
                    draft_preview=draft_preview,
                    served_rows=served_rows,
                    target_failure_reason=target_failures[0] if target_failures else None,
                )
            if kpi.kpi_type == "composite":
                response = await _finalize_composite(kpi, response, kpi_security_rules)
            else:
                response = _stamp_row_security_restriction(response, kpi_security_rules)
            if cache_result is not None:
                cache_result(kpi, response)
        result_map[kpi.id] = response
        eval_cache[str(kpi.id)] = {
            "value": _evaluated_kpi_value(response),
            "target": response.target,
            "error_reason": _child_error_reason(response),
            "restricted": bool(response.row_security_restricted),
        }

    return result_map


def _evaluated_kpi_value(response: KPIEvaluateResponse) -> Decimal | float | None:
    return kpi_number(response.value_str) if response.value_str is not None else response.value


def _kpi_evaluated_value_expression(kpi: KPI) -> str | None:
    # The deployed definition still carries this expression for validation
    # and visibility. The composite's runtime value comes from its children.
    return getattr(kpi, "expression", None) if getattr(kpi, "kpi_type", None) != "composite" else None


def _kpi_dependency_expressions(kpi: KPI, *, for_evaluation: bool) -> tuple[str, ...]:
    """Select expression dependencies for evaluation or definition maintenance."""
    return tuple(
        expression
        for expression in (
            _kpi_evaluated_value_expression(kpi) if for_evaluation else getattr(kpi, "expression", None),
            _kpi_target_expression(kpi) if for_evaluation else _saved_target_expression(kpi),
        )
        if expression
    )


def _kpi_reference_names(kpi: KPI, *, for_evaluation: bool = False) -> set[str]:
    """Extract direct ``kpi()`` references from value and target expressions."""
    names: set[str] = set()
    for expression in _kpi_dependency_expressions(kpi, for_evaluation=for_evaluation):
        names.update(_expression_kpi_references(expression))
    return names


def _kpi_dependency_publication_times(kpis) -> dict[str, datetime | None]:
    """An evaluation must start after the latest publication in its graph."""
    graph = build_graph([
        {
            "id": kpi.id, "name": kpi.name, "expression": kpi.expression,
            "target_expression": _kpi_target_expression(kpi), "parent_kpi_id": kpi.parent_kpi_id,
        }
        for kpi in kpis
    ])
    order, _ = topological_sort(graph)
    publication_times = {kpi.name: getattr(kpi, "deployed_at", None) for kpi in kpis}
    for name in order:
        candidates = [publication_times[name], *(
            publication_times.get(dep) for dep in graph[name].depends_on
        )]
        publication_times[name] = max((stamp for stamp in candidates if stamp is not None), default=None)
    return publication_times


def _kpi_dependency_cache_version(
    kpi: KPI,
    kpis_by_name: dict[str, KPI],
    kpis_by_id: dict[UUID, KPI],
    definition_version: str | None,
    *,
    include_publication: bool = False,
) -> str:
    """Fingerprint a draft KPI and its transitive value/target dependencies.

    Local eviction handles the current replica. This fingerprint is read from
    the authoritative model rows on each cache admission, so another replica
    naturally misses a warm dependent after update, delete, or revert without
    relying on a cross-process invalidation event. Composite parent-to-child
    ownership is also a dependency edge: child scoring definitions affect the
    parent even when neither expression contains ``kpi()``.
    """
    pending = [kpi]
    visited: set[UUID] = set()
    components: list[dict[str, object]] = []
    children_by_parent: dict[UUID, list[KPI]] = {}
    for candidate in kpis_by_id.values():
        parent_kpi_id = getattr(candidate, "parent_kpi_id", None)
        if parent_kpi_id is not None:
            children_by_parent.setdefault(parent_kpi_id, []).append(candidate)

    while pending:
        current = pending.pop()
        current_id = getattr(current, "id", None)
        if current_id is None or current_id in visited:
            continue
        visited.add(current_id)
        updated_at = getattr(current, "updated_at", None)
        components.append({
            "id": str(current_id),
            "name": getattr(current, "name", None),
            "updated_at": updated_at.isoformat() if updated_at else None,
            "is_deployed": (
                bool(getattr(current, "is_deployed", False))
                if include_publication else None
            ),
            "deployed_at": getattr(current, "deployed_at", None) if include_publication else None,
            "expression": getattr(current, "expression", None),
            "target_expression": _kpi_target_expression(current),
            "target_type": getattr(current, "target_type", None),
            "target_value": getattr(current, "target_value", None),
            "target_measure_id": str(_kpi_target_measure_id(current) or ""),
            "value_measure_id": str(getattr(current, "value_measure_id", "") or ""),
            "goal_measure_id": str(getattr(current, "goal_measure_id", "") or ""),
            "target_period": getattr(current, "target_period", None),
            "kpi_type": getattr(current, "kpi_type", None),
            "parent_kpi_id": str(getattr(current, "parent_kpi_id", "") or ""),
            "weight": getattr(current, "weight", None),
            "direction": getattr(current, "direction", None),
            "presentation_meta": getattr(current, "presentation_meta", None),
            "business_definition": getattr(current, "business_definition", None),
            "calc_agg_mode": getattr(current, "calc_agg_mode", None),
            "at_grain": getattr(current, "at_grain", None),
            "non_additive_agg": getattr(current, "non_additive_agg", None),
            "carry_forward": getattr(current, "carry_forward", None),
            "inner_agg": getattr(current, "inner_agg", None),
            "inner_grain": getattr(current, "inner_grain", None),
            "outer_agg": getattr(current, "outer_agg", None),
            "time_dimension_id": str(getattr(current, "time_dimension_id", "") or ""),
        })
        for reference_name in sorted(_kpi_reference_names(current)):
            referenced_kpi = kpis_by_name.get(reference_name)
            if referenced_kpi is None:
                # A deleted or as-yet-unresolved reference is value-affecting:
                # preserve that state in the fingerprint rather than reusing a
                # value calculated while the referenced KPI existed.
                components.append({
                    "id": None,
                    "name": reference_name,
                    "updated_at": None,
                    "expression": None,
                    "target_expression": None,
                })
            else:
                pending.append(referenced_kpi)
        pending.extend(children_by_parent.get(current_id, ()))

    canonical = json.dumps(
        sorted(components, key=lambda component: (str(component["id"]), str(component["name"]))),
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"{definition_version or '_'}:deps:{digest}"


def _dependent_kpi_ids(
    kpis: list[KPI],
    seed_kpi_id: UUID,
    seed_names: set[str],
    *,
    prior_parent_kpi_id: UUID | None = None,
) -> list[UUID]:
    """Return reverse closure through expression/target and ownership edges."""
    reverse_dependencies: dict[UUID, set[UUID]] = {}
    ids_by_name: dict[str, set[UUID]] = {}
    known_ids = {candidate.id for candidate in kpis}

    # Textual references resolve by name, so all names must be indexed before
    # adding reverse edges. Building both in one unordered pass loses an edge
    # whenever the referring KPI appears before its referent in the DB result.
    for candidate in kpis:
        ids_by_name.setdefault(candidate.name, set()).add(candidate.id)

    for candidate in kpis:
        for reference_name in _kpi_reference_names(candidate):
            for referenced_id in ids_by_name.get(reference_name, ()):
                reverse_dependencies.setdefault(referenced_id, set()).add(candidate.id)
            # Retain reverse invalidation through a rename/deletion where the
            # reference is no longer resolvable by its old name.
            if reference_name in seed_names:
                reverse_dependencies.setdefault(seed_kpi_id, set()).add(candidate.id)
        parent_kpi_id = getattr(candidate, "parent_kpi_id", None)
        if parent_kpi_id in known_ids:
            reverse_dependencies.setdefault(candidate.id, set()).add(parent_kpi_id)

    # Update/revert query after committing the new definition. Preserve the
    # prior ownership edge as well so a child reassignment evicts both its old
    # composite parent and every textual consumer of that parent.
    if prior_parent_kpi_id in known_ids:
        reverse_dependencies.setdefault(seed_kpi_id, set()).add(
            prior_parent_kpi_id,
        )

    pending = [seed_kpi_id]
    seen_ids = {seed_kpi_id}
    while pending:
        referenced_id = pending.pop()
        for dependent_id in reverse_dependencies.get(referenced_id, ()):
            if dependent_id not in seen_ids:
                seen_ids.add(dependent_id)
                pending.append(dependent_id)
    return sorted(seen_ids, key=str)


async def _invalidate_kpi_and_dependents(
    db,
    model_id: UUID,
    kpi_id: UUID,
    *names: str,
    prior_parent_kpi_id: UUID | None = None,
) -> None:
    """Evict one KPI and every transitive value/target dependent locally."""
    result = await db.execute(select(KPI).where(KPI.model_id == model_id))
    kpis = list(result.scalars().all())
    get_kpi_cache().invalidate_kpis(
        _dependent_kpi_ids(
            kpis,
            kpi_id,
            {name for name in names if name},
            prior_parent_kpi_id=prior_parent_kpi_id,
        ),
    )


_KPI_REFERENCE_UNAVAILABLE_LABEL = 'KPI "{name}" is not available'


async def _resolve_referenced_kpi_values(
    expression: str,
    db,
    model: Model,
    bearer: str,
    measure_map: dict,
    *,
    persona_id: str | None,
    require_publication: bool = False,
    draft_preview: bool = False,
    compiled_request_filters: list[str] | None = None,
    security_sink: set[str] | None = None,
    failure_sink: list[str] | None = None,
    target_expression: str | None = None,
    target_failures: list[str] | None = None,
) -> dict[str, Decimal | float | None]:
    """Resolve preview references through the saved KPI dependency evaluator."""
    value_names = _expression_kpi_references(expression)
    names = value_names | _expression_kpi_references(target_expression)
    if not names:
        return {}
    served_by_id = await _evaluation_served_kpis(db, model, draft_preview=draft_preview)
    served_rows = await _kpi_served_rows(db, model) if served_by_id is not None else None
    if served_rows is not None:
        measure_map = {m.name: m for m in await _kpi_measure_rows(db, model.id, served_rows)}
    kpis: dict[UUID, KPI] = {}
    reference_ids = await _load_kpi_evaluation_dependencies(
        db, model, bearer, kpis, served_by_id=served_by_id, persona_id=persona_id,
        require_publication=require_publication, draft_preview=draft_preview,
        reference_names=names,
    )
    results = await _evaluate_kpi_graph(
        db, model, bearer, measure_map, kpis, *_build_kpi_evaluation_graph(kpis, reference_ids),
        effective_persona_id=persona_id, compiled_request_filters=compiled_request_filters,
        request_filtered=bool(compiled_request_filters),
        draft_preview=draft_preview, served_rows=served_rows,
    )
    values = {}
    for name in sorted(names):
        response = results.get(reference_ids.get(name))
        values[name] = None
        failures = failure_sink if name in value_names else target_failures
        if response is None:
            # A reference the caller may not evaluate is a failure, never a
            # missing value that coalesce or div could replace with a number.
            if failures is not None:
                failures.append(_KPI_REFERENCE_UNAVAILABLE_LABEL.format(name=name))
            continue
        if security_sink is not None:
            security_sink.update(response.security_rules_applied)
        if response.row_security_restricted:
            if security_sink is not None:
                security_sink.add(ROW_SECURITY_DENY_ALL_RULE_ID)
        elif reason := _child_error_reason(response):
            if failures is not None:
                failures.append(reason)
        else:
            values[name] = _evaluated_kpi_value(response)
    return values


# ---- Evaluate endpoints ----


async def _kpi_outer_cache_allowed(db, model_id: UUID) -> bool:
    """Return whether the model-service KPI result cache is safe to use.

    Row-security identity is compiled in query-router from the caller's full
    roles, groups, claims, and current rule definitions. Reproducing that
    policy compiler in model-service would create a second security authority,
    and user-mapping rows can change outside the control plane. Bypass this
    outer cache whenever any enabled RLS rule exists; query-router retains its
    own principal/policy-aware cache.
    """
    result = await db.execute(
        select(RowSecurityRule.id).where(
            RowSecurityRule.model_id == model_id,
            RowSecurityRule.is_enabled.is_(True),
        ).limit(1)
    )
    return not bool(result.scalars().all())


def _has_cross_model_measure(measures: list[Measure]) -> bool:
    """Conservatively identify values whose child-model context is not in the cache key.

    The deployed measure rows are the query owner's selected semantic surface.
    A composite program or a direct cross-model reference may reach another
    model, whose grants, deployment and data epoch are not represented by the
    home-model KPI cache. Do not guess a dependency vector here.
    """
    return any(
        is_composite(measure)
        or getattr(measure, "semantic_program_id", None) is not None
        or getattr(measure, "cross_model_source_measure_id", None) is not None
        for measure in measures
    )


def _kpi_has_cross_model_dependency(
    kpi: KPI, kpis_by_id: dict[UUID, KPI], measures: list[Measure],
) -> bool:
    """Find cross-model operands reachable from this deployed KPI tree."""
    measures_by_name = {measure.name.casefold(): measure for measure in measures}
    measures_by_id = {measure.id: measure for measure in measures}
    kpis_by_name = {item.name: item for item in kpis_by_id.values()}
    children: dict[UUID, list[KPI]] = {}
    for item in kpis_by_id.values():
        parent_kpi_id = getattr(item, "parent_kpi_id", None)
        if parent_kpi_id is not None:
            children.setdefault(parent_kpi_id, []).append(item)
    reachable: dict[UUID, Measure] = {}
    visited: set[UUID] = set()

    def visit(node: KPI) -> None:
        if node.id in visited:
            return
        visited.add(node.id)
        expressions = [
            getattr(node, "expression", None),
            _kpi_target_expression(node),
        ]
        for expression in filter(None, expressions):
            for name in extract_measure_names(expression):
                operand = measures_by_name.get(name.casefold())
                if operand is not None:
                    reachable[operand.id] = operand
            for name in extract_kpi_references(expression):
                referenced = kpis_by_name.get(name)
                if referenced is not None:
                    visit(referenced)
        for measure_id in (
            _kpi_target_measure_id(node),
            getattr(node, "value_measure_id", None),
            getattr(node, "goal_measure_id", None),
        ):
            operand = measures_by_id.get(measure_id) if measure_id else None
            if operand is not None:
                reachable[operand.id] = operand
        for child in children.get(node.id, ()):
            visit(child)

    visit(kpi)
    return _has_cross_model_measure(list(reachable.values()))


def _batch_outer_cache_allowed_for_request(
    request_filters: list[dict] | None,
    effective_persona_id: str | None,
    model_cache_allowed: bool,
    session_vars: dict[str, str] | None = None,
) -> bool:
    """Return whether an evaluate-batch request may use the outer cache.

    Bug-9453: a request carrying model parameters is scoped like a filtered
    one, so its values are never read from or written to the shared cache.
    """
    return (
        not request_filters
        and not _kpi_transport_scope()
        and not session_vars
        and effective_persona_id is None
        and model_cache_allowed
    )


async def _evaluate_python_expression(
    expression: str,
    ctx: EvaluationContext,
    provider: MeasureValueProvider,
) -> Decimal | float | KPIEvaluateResponse | None:
    """Evaluate a scalar without discarding a failed calculation response."""
    expression_ctx = EvaluationContext(
        kpi_id=ctx.kpi_id,
        kpi_name=ctx.kpi_name,
        expression=expression,
        calc_agg_mode=ctx.calc_agg_mode,
    )
    response = await run_evaluation_pipeline(expression_ctx, provider)
    if response.error:
        return _result_to_response(response)
    return kpi_number(response.value_str) if response.value_str is not None else response.value


async def _evaluate_python_target(
    expression: str, ctx: EvaluationContext, provider: MeasureValueProvider,
) -> Decimal | float | KPIEvaluateResponse | None:
    if not provider.evaluate_time_intelligence and expression_has_time_intelligence(expression):
        return _failed_evaluation(ctx.kpi_id, _TARGET_QUERY_FAILED_LABEL)
    return await _evaluate_python_expression(expression, ctx, provider)


def _kpi_cache_key_components(kpi: KPI) -> tuple[str | None, list[dict] | None, dict | None, str | None]:
    """Derive the (calc_agg_mode, filters, time_context, definition_version)
    components of the KPI evaluation cache key from the KPI's own definition.

    F-017-28: the cache key already *accepts* calc_agg_mode / filters /
    time_context (kpi_cache._make_key), but the single-KPI evaluate endpoint
    used to pass none — the key was correct only because the endpoint applies
    no request-level filters and the KPI's definitional filters are immutable
    between cache invalidations (any KPI edit calls invalidate_kpi). That made
    the key *safe* rather than *correct by construction*: two KPIs that differ
    only in their definitional filters/calc-mode would still key distinctly via
    kpi_id, but the documented key fields stayed empty, so the spec'd contract
    was unmet and a future change that fed request filters through the same
    code path would have keyed identically and bled results across slices.

    We now populate the key from the KPI definition so the key reflects every
    input that affects the value. The result value is unchanged (the same KPI
    keys to the same components every render); the key is simply faithful to
    the spec and robust if request-level filters are ever wired in.

    Bug-7242: ``definition_version`` (the KPI's ``updated_at`` timestamp)
    ensures that a definition change on one replica naturally misses caches
    on other replicas that read the new row, bounding cross-replica staleness
    to the DB read rather than the TTL.
    """
    calc_agg_mode = getattr(kpi, "calc_agg_mode", None)
    filters: list[dict] | None = None
    time_context: dict | None = None
    bd = getattr(kpi, "business_definition", None)
    if isinstance(bd, dict):
        raw_filters = bd.get("filters")
        if isinstance(raw_filters, list) and raw_filters:
            filters = raw_filters
        # The time window (relative or absolute) is the time-context input that
        # shifts the value. Exclude the volatile ``_compiled`` SQL cache — it is
        # derived from these inputs, not an independent dimension.
        tw = bd.get("time_window")
        if isinstance(tw, dict) and tw:
            time_context = tw
    # Bug-7242: include the definition's updated_at as a version stamp
    updated_at = getattr(kpi, "updated_at", None)
    def_version = updated_at.isoformat() if updated_at else None
    return calc_agg_mode, filters, time_context, def_version


async def _single_kpi_cache_definition_version(
    db,
    model_id: UUID,
    kpi: KPI,
    served_definition_version: str | None,
    definition_version: str | None,
    *,
    model: Model | None = None,
) -> str | None:
    """Fingerprint value dependencies and, when served, their publication state.

    Snapshot definitions define the dependency graph; live publication flags
    overlay that graph. Including both makes an unpublish visible on every
    replica before a cached composite can be reused.
    """
    if not (_kpi_reference_names(kpi) or kpi.kpi_type == "composite"):
        if served_definition_version:
            return f"{served_definition_version}:{kpi.is_deployed}:{kpi.deployed_at}"
        return definition_version
    result = await db.execute(select(KPI).where(KPI.model_id == model_id))
    all_kpis = list(result.scalars().all())
    if served_definition_version and model is not None:
        resolved, _ = await resolve_served_kpis(db, model, all_kpis)
        by_id = {item.kpi.id: item.kpi for item in resolved}
        root = by_id.get(kpi.id, kpi)
        fingerprint = _kpi_dependency_cache_version(
            root,
            {candidate.name: candidate for candidate in by_id.values()},
            by_id,
            definition_version,
            include_publication=True,
        )
        return f"{served_definition_version}:{fingerprint}"
    if served_definition_version:
        return served_definition_version
    return _kpi_dependency_cache_version(
        kpi,
        {candidate.name: candidate for candidate in all_kpis},
        {candidate.id: candidate for candidate in all_kpis},
        definition_version,
    )


@router.post(
    "/{kpi_id}/evaluate",
    response_model=KPIEvaluateResponse,
    dependencies=[require_role("viewer", embed_capability="query")],
)
async def evaluate_kpi(
    project_id: UUID,
    model_id: UUID,
    kpi_id: UUID,
    request: Request,
    persona_id: UUID | None = Query(default=None),
    deployed_only: bool = Query(
        default=True,
        description=(
            "Evaluate the DEPLOYED definition only (Bug-9881). Default true: "
            "KPI evaluation is a consumption route like every other BI-facing "
            "read, so a served number always comes from the deployed model "
            "snapshot and an undeployed model is withheld rather than "
            "evaluated from the live editor draft. Only the SPA's KPI "
            "authoring panel passes false, to preview a draft it is editing."
        ),
    ),
    session_vars: dict[str, str] | None = Body(
        default=None, embed=True,
        description=(
            "Bug-9453: the caller's model parameters as ``app.<name>`` session "
            "variables (an XMLA Execute's <Parameters>). Applied to every "
            "query of this evaluation; a parameter-scoped value is not cached."
        ),
    ),
    current_user: CurrentUser = Depends(get_current_user),
    query_scope: Annotated[None, Depends(_requested_kpi_scope)] = None,
    expected_deploy_epoch: Annotated[int | None, Query(ge=0)] = None,
) -> KPIEvaluateResponse:
    # Capture only lineage returned by the governed queries in this evaluation.
    # Cached/simple responses retain their previously pinned lineage; missing
    # lineage or Python/composite fallback remains unprovable for AI consumers.
    lineage: list[list[dict[str, str]] | None] = []
    token = _kpi_result_lineage.set(lineage)
    vars_token = _kpi_session_vars.set(
        dict(session_vars) if isinstance(session_vars, dict) and session_vars else None
    )
    try:
        response = await _evaluate_kpi_internal(
            project_id, model_id, kpi_id, request,
            persona_id=persona_id, deployed_only=deployed_only,
            current_user=current_user,
            expected_deploy_epoch=expected_deploy_epoch,
        )
        deployment = (_kpi_query_scope.get() or {}).get("_admitted_deployment")
        if deployment is not None:
            async with asynccontextmanager(get_tenant_db)(current_user.tenant_id) as db:
                await _require_current_kpi_deployment(db, model_id, deployment)
        if (
            lineage and all(part for part in lineage)
            and response.evaluation_path == "sql"
            and response.composite_status is None
        ):
            response.bound_source_columns = [
                column for part in lineage for column in part
            ]
        if response.bound_source_columns is not None and not is_internal_request_header(
            request.headers.get(INTERNAL_BYPASS_HEADER),
        ):
            return response.model_copy(update={"bound_source_columns": None})
        return response
    finally:
        _kpi_session_vars.reset(vars_token)
        _kpi_result_lineage.reset(token)


async def _evaluate_kpi_internal(
    project_id: UUID,
    model_id: UUID,
    kpi_id: UUID,
    request: Request,
    persona_id: UUID | None,
    deployed_only: bool,
    current_user: CurrentUser,
    expected_deploy_epoch: int | None = None,
) -> KPIEvaluateResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        kpi = await load_scoped_record(db, KPI, kpi_id, model_id=model_id)
        if kpi is None:
            raise HTTPException(status_code=404, detail="KPI not found")

        # F-017-12 / Bug-8728: effective binding, not coarse token role.
        # Non-privileged consumers must pass the deployed-publication gate
        # below; is_privileged still enables builder-authoring previews.
        is_privileged = await caller_has_role(
            db, current_user, project_id, "modeler", model_id,
        )
        model = await db.get(Model, model_id)
        if model is None:
            raise HTTPException(status_code=404, detail="Model not found")
        if (deployment := _admit_kpi_deployment(model, expected_deploy_epoch)) is not None:
            _kpi_query_scope.get()["_admitted_deployment"] = deployment
        if not deployed_only and not is_privileged:
            raise HTTPException(status_code=404, detail="KPI not found")
        require_publication = deployed_only

        # F-017-01 / F-013-04: the deployed model snapshot is the SINGLE serving
        # authority for the KPI DEFINITION of every consumption call: a
        # definition edit reaches the scorecard only after model deploy.
        # ``served_def_version`` anchors the cache key to the deployed
        # (version, epoch) so a cached value only changes on redeploy. The
        # Model Builder, the one caller allowed to clear the flag, evaluates
        # the live definition it is editing, including an edit to a KPI that
        # is in the deployment.
        served_def_version: str | None = None
        served_model: Model | None = None
        draft_preview = not deployed_only
        if deployed_only:
            try:
                _resolved = await resolve_served_kpi(db, model, kpi)
            except KpiSnapshotInvalidError as exc:
                # DEPLOYED_SNAPSHOT_INVALID — fail closed, never fall back to live.
                raise HTTPException(
                    status_code=409,
                    detail=f"{KpiSnapshotInvalidError.error_code}: {exc}",
                )
            if isinstance(_resolved, ResolvedKpi):
                kpi = _resolved.kpi
                served_def_version = f"{_resolved.deployed_version_id}:{_resolved.deploy_epoch}"
                served_model = model
            elif isinstance(_resolved, Withheld):
                raise HTTPException(status_code=404, detail="KPI not found")
            else:
                # Bug-9881: Undeployed model on a CONSUMPTION call. There is no
                # serving authority at all, so the live editor draft must not be
                # served — mirror the withheld outcome instead of falling back.
                raise HTTPException(
                    status_code=404,
                    detail="KPI not found: the model has no deployed version",
                )
        if deployed_only and not _kpi_published_for_consumption(kpi, model):
            raise HTTPException(status_code=404, detail="KPI not found")
        # Bug-10266: the deployed fields a served definition names.
        served_rows = await _kpi_served_rows(db, served_model)

        # The model service checks each served definition through router explain.
        persona = await resolve_effective_persona(
            db, current_user=current_user, model_id=model_id,
            requested_persona_id=persona_id,
        )
        effective_persona_id: str | None = str(persona.id) if persona else None
        bearer = forward_user_token(current_user)
        if not await _kpi_visible_for_evaluation(
            kpi, db=db, model=model, persona_id=effective_persona_id, bearer=bearer,
            require_publication=require_publication, draft_preview=draft_preview,
        ):
            raise HTTPException(status_code=404, detail="KPI not found")

        # Cache check — AFTER authorization (draft + persona) to prevent
        # leaking results across privilege levels. user_id and persona_id are
        # included in the cache key because query-router applies row-security
        # and persona-specific policies per caller/persona combination.
        _cache = get_kpi_cache()
        # F-017-28: key on the KPI's own calc-mode / filters / time-window so
        # the cache key reflects every value-affecting input (see
        # _kpi_cache_key_components). These are stable per KPI between
        # invalidations, so the cached value is unchanged.
        _ck_calc_mode, _ck_filters, _ck_time_ctx, _ck_def_ver = _kpi_cache_key_components(kpi)
        # F-017-01: for a deployed model the served definition IS the deployed
        # snapshot, so key on (version, epoch); it changes only on redeploy. For
        # an undeployed draft fall back to the KPI's updated_at (Bug-7242).
        _ck_def_ver = served_def_version or _ck_def_ver
        # F-017-03 (Bug-7989): fold the model data-freshness epoch into the key so
        # a successful data/aggregate/pocket refresh invalidates stale entries on
        # every replica without waiting out the TTL.
        _ck_data_epoch = int(getattr(model, "data_epoch", 0) or 0)
        _outer_cache_allowed = (
            effective_persona_id is None
            # Bug-9453: a parameter-scoped value is never shared.
            and not _kpi_session_vars.get()
            and not _kpi_transport_scope()
            and await _kpi_outer_cache_allowed(db, model_id)
        )
        _served_measure_rows = None
        if _outer_cache_allowed:
            # The router owns transitive child authorization and generation.
            # This outer cache has only home-model identity, so a value that
            # could use a cross-model measure must reach that owner each time.
            _served_measure_rows = await _kpi_measure_rows(db, model_id, served_rows)
            _outer_cache_allowed = not _has_cross_model_measure(_served_measure_rows)
        if _outer_cache_allowed:
            _ck_def_ver = await _single_kpi_cache_definition_version(
                db, model_id, kpi, served_def_version, _ck_def_ver, model=model,
            )
        cached = (
            _cache.get(
                current_user.tenant_id, model_id, kpi_id,
                calc_agg_mode=_ck_calc_mode, filters=_ck_filters,
                time_context=_ck_time_ctx,
                user_id=current_user.user_id, persona_id=effective_persona_id,
                definition_version=_ck_def_ver,  # Bug-7242 / F-017-01
                data_epoch=_ck_data_epoch,  # F-017-03
            )
            if _outer_cache_allowed else None
        )
        if cached is not None:
            return cached

        # Bug-10266: measures and the time dimension of a served definition
        # come from the deployed snapshot, so a draft rename or delete cannot
        # break a deployed KPI's evaluation.
        if _served_measure_rows is None:
            _served_measure_rows = await _kpi_measure_rows(db, model_id, served_rows)
        measure_map = {m.name: m for m in _served_measure_rows}

        kpi_objs = {kpi.id: kpi}
        reference_ids = None
        if kpi.kpi_type == "composite" or _kpi_reference_names(kpi, for_evaluation=True):
            definitions = await _evaluation_served_kpis(db, model, draft_preview=draft_preview)
            reference_ids = await _load_kpi_evaluation_dependencies(
                db, model, bearer, kpi_objs, served_by_id=definitions,
                persona_id=effective_persona_id, require_publication=require_publication,
                draft_preview=draft_preview,
            )
        result = await _evaluate_kpi_graph(
            db, model, bearer, measure_map, kpi_objs, *_build_kpi_evaluation_graph(kpi_objs, reference_ids),
            effective_persona_id=effective_persona_id, draft_preview=draft_preview, served_rows=served_rows,
        )
        response = result[kpi_id]
        if _outer_cache_allowed:
            _cache.put(
                current_user.tenant_id, model_id, kpi_id, response,
                calc_agg_mode=_ck_calc_mode, filters=_ck_filters, time_context=_ck_time_ctx,
                user_id=current_user.user_id, persona_id=effective_persona_id,
                definition_version=_ck_def_ver, data_epoch=_ck_data_epoch,
            )
        return response
    raise HTTPException(status_code=500, detail="DB session exhausted")


async def _compile_kpi_request_filters(
    db, model: Model, model_id: UUID, filters: list[dict] | None, *, use_deployed: bool = True,
) -> list[str] | None:
    if not filters:
        return None
    try:
        deployed_filter_metadata = await resolve_served_filter_metadata(db, model) if use_deployed else None
    except KpiSnapshotInvalidError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"{KpiSnapshotInvalidError.error_code}: {exc}",
        )
    if deployed_filter_metadata is not None:
        dim_name_map, dim_type_map = deployed_filter_metadata
    else:
        dim_rows = await db.execute(
            select(Dimension).where(Dimension.model_id == model_id)
        )
        dim_objs = list(dim_rows.scalars().all())
        dim_name_map = {str(d.id): d.name for d in dim_objs}
        dim_type_map = await _dimension_data_types(db, dim_objs)
    if not dim_name_map:
        raise HTTPException(
            status_code=400,
            detail="Invalid request filters: no deployed dimensions match the request.",
        )
    param_rows = await db.execute(
        select(ModelParameter).where(ModelParameter.model_id == model_id)
    )
    param_defaults = {p.name: p.default_value for p in param_rows.scalars().all()
                      if p.default_value is not None}
    from src.kpi_business_builder import _compile_filters

    try:
        return _compile_filters(
            filters, dim_name_map, param_defaults, dim_type_map,
            strict=True, parameter_placeholders=_request_parameter_names(),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid request filters: {exc}",
        ) from exc


# ---------------------------------------------------------------------------
# Ad-hoc evaluation (F-01)
# ---------------------------------------------------------------------------

async def _adhoc_served_date_rows(
    db, model: Model, current_user: CurrentUser, project_id: UUID, persona_id: UUID | None,
    *, is_privileged: bool,
) -> ServedSemanticRows | None:
    scope = _kpi_query_scope.get()
    if is_privileged and not (persona_id or scope):
        return None

    deployment = (model.deployed_version_id, model.deploy_epoch)
    surface = await catalogue_surface(
        db, current_user, project_id, model.id,
        persona_id=persona_id, deployed_only=True, query_scope=scope,
    )
    if deployment[0] is None or str(deployment[0]) != surface["deployed_version_id"]:
        raise HTTPException(status_code=409, detail="Deployed model changed; reload its field surface")
    served = await _kpi_served_rows(db, model)
    visible_ids = set(surface["dimensions"])
    if scope is not None:
        scope["_admitted_deployment"] = deployment
    return ServedSemanticRows(
        served.measures, [d for d in served.dimensions if str(d.id) in visible_ids],
    )


def _adhoc_time_dimension_id(dimensions: dict[str, str], reference: str) -> UUID | None:
    wanted = reference.strip()
    return UUID(wanted) if wanted in dimensions else next(
        (UUID(dim_id) for dim_id, name in dimensions.items() if name == wanted), None,
    )


@router.post(
    "/evaluate-adhoc",
    response_model=KPIEvaluateResponse,
    dependencies=[require_role("viewer", embed_capability="query")],
)
async def evaluate_adhoc(
    project_id: UUID,
    model_id: UUID,
    body: KPIAdhocRequest,
    request: Request,
    persona_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
    query_scope: Annotated[None, Depends(_requested_kpi_scope)] = None,
) -> KPIEvaluateResponse:
    """Evaluate an ad-hoc KPI expression without saving.

    Used by the wizard live preview to test expressions against real data.
    """
    token = _kpi_session_vars.set(dict(body.session_vars) if body.session_vars else None)
    try:
        response = await _evaluate_adhoc(project_id, model_id, body, persona_id, current_user)
    finally:
        _kpi_session_vars.reset(token)
    if deployment := (_kpi_query_scope.get() or {}).get("_admitted_deployment"):
        async with asynccontextmanager(get_tenant_db)(current_user.tenant_id) as db:
            await _require_current_kpi_deployment(db, model_id, deployment)
    return response


async def _evaluate_adhoc(
    project_id: UUID,
    model_id: UUID,
    body: KPIAdhocRequest,
    persona_id: UUID | None,
    current_user: CurrentUser,
) -> KPIEvaluateResponse:
    import time as _time
    start_ms = _time.monotonic_ns()

    # Bug-7231: each ad-hoc evaluation runs a live query against the source, and
    # the wizard preview fires one per keystroke. Cap it PER USER so a single
    # client cannot storm the source with unsaved preview queries. This reuses
    # the bounded/shared action-quota engine (the same ``limits`` store the
    # platform limiter uses -- per-replica by default, a single ceiling across
    # replicas when ``RATE_LIMIT_STORAGE_URI`` is set), NOT an unbounded
    # per-process counter. Config-driven; 0 disables the cap.
    _adhoc_per_min = int(system_snapshot_get("rate_limit.adhoc_kpi_per_minute"))
    if _adhoc_per_min > 0 and not consume_action_quota(
        "kpi.evaluate_adhoc",
        str(current_user.tenant_id),
        str(current_user.user_id),
        limit=f"{_adhoc_per_min}/minute",
    ):
        _retry_after = str(int(system_snapshot_get("rate_limit.retry_after_seconds")))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"Ad-hoc KPI evaluation is limited to {_adhoc_per_min} previews "
                "per minute. Pause a moment and try again."
            ),
            headers={"Retry-After": _retry_after},
        )

    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(
            db, project_id=project_id, model_id=model_id
        )

        bearer = (
            forward_user_token(current_user)
        )

        # Load measures for the model
        measure_rows = await db.execute(
            select(Measure).where(Measure.model_id == model_id)
        )
        measure_map = {m.name: m for m in measure_rows.scalars().all()}

        persona = await resolve_effective_persona(
            db, current_user=current_user, model_id=model_id,
            requested_persona_id=persona_id,
        )
        effective_persona_id: str | None = str(persona.id) if persona else None
        # F-017-12 / Bug-8728: effective binding, not coarse token role.
        is_privileged = await caller_has_role(
            db, current_user, project_id, "modeler", model_id,
        )
        draft_preview = is_privileged
        require_publication = not draft_preview
        edit_settings = {}
        edited_kpi = None
        definition = body.business_definition
        definition_patch = {}
        saved_value = None
        preview_time_dimension = body.time_dimension
        edit_date_id = None
        has_date_edit = False
        adhoc_expression = body.expression
        adhoc_target_expression = body.target_expression if not body.edit else None
        adhoc_target_value: Decimal | None = None
        if body.edit:
            if not is_privileged:
                raise HTTPException(status_code=403, detail="KPI edit preview requires modeler access")
            kpi = await db.scalar(
                scoped_select(KPI, model_id=model_id, project_id=project_id).where(KPI.id == body.edit.kpi_id)
            )
            if kpi is None:
                raise HTTPException(status_code=404, detail="KPI not found")
            edited_kpi = kpi
            definition_patch = body.edit.changes.model_dump(
                exclude_unset=True,
                include={"business_definition", "expression", "time_dimension_id", *KPI_TARGET_FIELDS},
            )
            # Legacy preview clients send evaluation settings at the top level.
            # Explicit PATCH fields take precedence when both forms are present.
            preview_fields = _KPI_PREVIEW_SETTINGS & type(body).model_fields.keys()
            changes = body.edit.changes.model_dump(
                exclude_unset=True, include=_KPI_PREVIEW_SETTINGS | {"business_definition"},
            )
            edit_settings = _resolve_kpi_evaluation_settings(
                kpi, changes, legacy_preview=body.model_dump(exclude_unset=True, include=preview_fields),
            )
            body = body.model_copy(update={field: edit_settings[field] for field in preview_fields})
            if definition_patch.get("business_definition", kpi.business_definition):
                has_date_edit = "time_dimension_id" in definition_patch
                if has_date_edit:
                    preview_time_dimension = None
                saved_value = await _reconcile_guided_kpi_edit(db, model_id, definition_patch, kpi)
                definition = definition_patch["business_definition"]
                if not preview_time_dimension:
                    edit_date_id = definition_patch.get("time_dimension_id")
            elif not kpi.business_definition:
                # Use the same prospective target as PATCH for a formula KPI.
                definition = None
                normalize_kpi_target_update(
                    {field: getattr(kpi, field) for field in KPI_TARGET_FIELDS}, definition_patch,
                )
                if definition_patch.get("target_measure_id"):
                    await ensure_ref_in_model(
                        db, Measure, ref_id=definition_patch["target_measure_id"],
                        model_id=model_id, project_id=project_id,
                        field_name="target_measure_id", noun="a measure in this model",
                    )
                adhoc_expression = definition_patch.get("expression", kpi.expression)
                adhoc_target_expression = definition_patch.get("target_expression", kpi.target_expression)
                target_type = definition_patch.get("target_type", kpi.target_type)
                if target_type == "static":
                    adhoc_target_value = definition_patch.get("target_value", kpi.target_value)
                elif target_type == "prior_period" and not adhoc_target_expression and adhoc_expression:
                    period = definition_patch.get("target_period", kpi.target_period)
                    adhoc_target_expression = _build_prior_period_target(adhoc_expression, period or body.trend_period)
                elif target_type == "measure" and not adhoc_target_expression:
                    target_id = definition_patch.get("target_measure_id", kpi.target_measure_id)
                    target_measure = next((m for m in measure_map.values() if m.id == target_id), None)
                    if target_measure is not None:
                        adhoc_target_expression = f"measure({json.dumps(target_measure.name)})"
                time_dimension_id = definition_patch.get("time_dimension_id", kpi.time_dimension_id)
                if "time_dimension_id" in definition_patch:
                    await _validate_kpi_edit_time_dimension_ref(db, project_id, model_id, time_dimension_id)
                preview_time_dimension = str(time_dimension_id) if time_dimension_id is not None else None
            else:
                raise HTTPException(status_code=400, detail="KPI edit preview requires a guided definition")
        else:
            _validate_presentation_bands(body.presentation_meta)

        # Build a minimal evaluation context from the request
        from src.kpi_evaluator import EvaluationContext, _sanitize_float
        from shared.semantic.kpi_formatter import KpiPresentation, format_variance
        from src.kpi_trend import evaluate_trend

        # If business_definition is provided, compile it first
        adhoc_compiled_expression: str | None = None
        adhoc_compiled_scope: dict | None = None
        adhoc_formula_expression: str | None = None
        adhoc_where: str | None = None
        adhoc_filter_where: str | None = None
        adhoc_time_where: str | None = None
        adhoc_has_bd = False
        adhoc_calendar_refusal: KPIUnsupportedCalendarError | None = None
        adhoc_ti_type: str | None = None
        adhoc_ti_grain: str | None = None
        adhoc_ti_n_periods: int | None = None
        adhoc_base_expression: str | None = None
        adhoc_tw_start_sql: str | None = None
        adhoc_tw_end_sql: str | None = None
        adhoc_tw_end_inclusive = False
        adhoc_share_type: str | None = None
        adhoc_share_dimension: str | None = None
        adhoc_share_n: int | None = None
        adhoc_filter_predicate_list: list[str] | None = None
        adhoc_time_column: str | None = None
        adhoc_time_dimension_id: UUID | None = None
        served_dates: ServedSemanticRows | None = None
        calendars: dict[str, tuple[str, int | None]] = {}
        adhoc_direction = body.direction

        if definition and isinstance(definition, dict):
            from src.kpi_business_builder import (
                compile_business_definition,
                validate_business_definition,
            )

            measures_all = list(measure_map.values())
            m_ids = {str(m.id) for m in measures_all}
            m_name_map = {str(m.id): m.name for m in measures_all}

            dims_result = await db.execute(
                select(Dimension).where(Dimension.model_id == model_id)
            )
            dims = list(dims_result.scalars().all())
            d_name_map = {str(d.id): d.name for d in dims}
            dimension_data_types = await _dimension_data_types(db, dims)
            window_dimension_id = time_window_dimension_id(definition)
            date_filter_ids = relative_filter_dimension_ids(definition)
            if window_dimension_id:
                date_filter_ids.add(window_dimension_id)
            if date_filter_ids or preview_time_dimension or edit_date_id:
                served_dates = await _adhoc_served_date_rows(
                    db, model, current_user, project_id, persona.id if persona else None,
                    is_privileged=is_privileged,
                )
            scoped_dates = served_dates is not None
            date_rows = served_dates or ServedSemanticRows(measures_all, dims)
            date_dimensions = date_rows.dimensions
            td_name_map = {str(d.id): d.name for d in date_dimensions if _is_time_dimension(d)}
            td_ids = set(td_name_map)
            d_name_map.update(td_name_map)
            date_refusal_status = 403 if scoped_dates else 400

            if has_date_edit and not scoped_dates:
                await _validate_kpi_edit_time_dimension_ref(db, project_id, model_id, edit_date_id)
            if date_filter_ids - td_ids or (scoped_dates and edit_date_id and str(edit_date_id) not in td_ids):
                raise HTTPException(status_code=date_refusal_status, detail=_GUIDED_DATE_DIMENSION_REQUIRED)

            adhoc_time_dimension_id = edit_date_id
            if preview_time_dimension:
                adhoc_time_dimension_id = _adhoc_time_dimension_id(td_name_map, preview_time_dimension)
                if adhoc_time_dimension_id is None:
                    raise HTTPException(status_code=date_refusal_status, detail=_GUIDED_DATE_DIMENSION_REQUIRED)
            adhoc_time_dimension_id = _validate_calculation_time_dimension(
                definition, adhoc_time_dimension_id,
            )
            if adhoc_time_dimension_id is not None:
                adhoc_time_column = td_name_map.get(str(adhoc_time_dimension_id))
                if adhoc_time_column is None:
                    raise HTTPException(status_code=date_refusal_status, detail=_GUIDED_DATE_DIMENSION_REQUIRED)
            bd_errors = validate_business_definition(
                definition, m_ids, set(d_name_map), td_ids,
            )
            if bd_errors:
                raise HTTPException(
                    status_code=400,
                    detail={"message": "Invalid business definition", "errors": bd_errors},
                )
            calendars = await _kpi_calendars(
                db, model, definition, date_rows, not scoped_dates,
                calculation_dimension_id=adhoc_time_dimension_id,
            )
            compile_kwargs = dict(
                dimension_data_types=dimension_data_types,
                parameter_placeholders=_request_parameter_names(),
                calendars=calendars,
            )
            try:
                compiled_bd = compile_business_definition(
                    definition, m_name_map, d_name_map, td_name_map, **compile_kwargs,
                )
            except KPIUnsupportedCalendarError as exc:
                # Prove binding before exposing a calendar refusal to a scoped caller.
                adhoc_calendar_refusal = exc
                compiled_bd = compile_business_definition(
                    definition, m_name_map, d_name_map, td_name_map,
                    bind_only=True, **compile_kwargs,
                )
            adhoc_expression = _guided_value_expression(definition_patch, compiled_bd.expression, saved_value)
            if body.edit:
                definition_patch.update(
                    expression=adhoc_expression,
                    target_type=compiled_bd.target_type,
                    target_expression=compiled_bd.target_expression,
                )
            adhoc_compiled_expression = adhoc_expression
            adhoc_direction = body.direction if body.edit else compiled_bd.direction
            adhoc_formula_expression = compiled_bd.expression
            adhoc_compiled_scope = {
                "summary": compiled_bd.summary,
                "summary_tokens": compiled_bd.summary_tokens,
                "filter_predicates": compiled_bd.filter_predicates,
                "time_window_predicates": compiled_bd.time_window_predicates,
                "direction": adhoc_direction,
            }
            adhoc_where = compiled_bd.where_clause
            adhoc_filter_where = (
                " AND ".join(compiled_bd.filter_predicates)
                if compiled_bd.filter_predicates else None
            )
            adhoc_time_where = (
                " AND ".join(compiled_bd.time_window_predicates)
                if compiled_bd.time_window_predicates else None
            )
            adhoc_has_bd = True
            adhoc_ti_type = compiled_bd.ti_type
            adhoc_ti_grain = compiled_bd.ti_grain
            adhoc_ti_n_periods = compiled_bd.ti_n_periods
            adhoc_base_expression = compiled_bd.base_expression
            adhoc_tw_start_sql = compiled_bd.time_window_start_sql
            adhoc_tw_end_sql = compiled_bd.time_window_end_sql
            adhoc_tw_end_inclusive = compiled_bd.time_window_end_inclusive
            adhoc_share_type = compiled_bd.share_type
            adhoc_share_dimension = compiled_bd.share_dimension
            adhoc_share_n = compiled_bd.share_n
            adhoc_filter_predicate_list = (
                compiled_bd.filter_predicates
                if compiled_bd.filter_predicates else None
            )
            if compiled_bd.target_expression:
                adhoc_target_expression = compiled_bd.target_expression
            elif compiled_bd.target_type == "prior_period":
                adhoc_target_expression = _build_prior_period_target(
                    adhoc_expression, compiled_bd.target_period or body.trend_period,
                )
            # F-017-14: a builder-compiled static target value must surface in
            # the preview too — otherwise a target_comparison builder KPI shows
            # no target/status until saved.
            if compiled_bd.target_value is not None:
                adhoc_target_value = compiled_bd.target_value

        scoped_preview = bool(effective_persona_id or _kpi_transport_scope())
        # Request filters select data on the serving surface. The preview's
        # authored definition still compiles separately above.
        compiled_request_filters = await _compile_kpi_request_filters(db, model, model_id, body.filters)
        if compiled_request_filters:
            adhoc_filter_predicate_list = [
                *(adhoc_filter_predicate_list or []), *compiled_request_filters,
            ]
            adhoc_filter_where = " AND ".join(adhoc_filter_predicate_list)
            adhoc_where = " AND ".join(part for part in (adhoc_filter_where, adhoc_time_where) if part)

        if not adhoc_expression:
            raise HTTPException(
                status_code=400,
                detail="Either expression or business_definition is required",
            )

        # Reject syntax through its owner before an unsupported compiler result
        # can reach fallback dependency parsing (Bug-12977).
        try:
            parse_kpi_expression(adhoc_expression)
            if adhoc_target_expression:
                parse_kpi_expression(adhoc_target_expression)
        except KPIExpressionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # Wizard/formula preview path: resolve the requested time dimension
        # (accepts a dimension id or name) so time-intelligence expressions
        # can evaluate through the decomposed machinery (F-017-01).
        if not adhoc_has_bd and preview_time_dimension:
            served_dates = await _adhoc_served_date_rows(
                db, model, current_user, project_id, persona.id if persona else None,
                is_privileged=is_privileged,
            )
            if served_dates is None:
                dims_result = await db.execute(select(Dimension).where(Dimension.model_id == model_id))
                date_dimensions = dims_result.scalars().all()
            else:
                date_dimensions = served_dates.dimensions
            td_name_map = {str(d.id): d.name for d in date_dimensions if _is_time_dimension(d)}
            adhoc_time_dimension_id = _adhoc_time_dimension_id(td_name_map, preview_time_dimension)
            if adhoc_time_dimension_id is None and served_dates is not None:
                raise HTTPException(status_code=403, detail=_GUIDED_DATE_DIMENSION_REQUIRED)
            adhoc_time_column = td_name_map.get(str(adhoc_time_dimension_id))
            calendars = await _kpi_calendars(
                db, model, None, served_dates, served_dates is None,
                calculation_dimension_id=adhoc_time_dimension_id,
            )

        use_bound_calendar = str(adhoc_time_dimension_id) in calendars
        if use_bound_calendar:
            calendar_type, fiscal_year_start_month = calendars[str(adhoc_time_dimension_id)]
        else:
            fiscal_year_start_month = await resolve_kpi_model_fiscal_month(
                db, model, draft_preview=served_dates is None,
            )
            calendar_type = _calendar_type_from_fiscal_month(fiscal_year_start_month)

        ctx = EvaluationContext(
            kpi_id=UUID("00000000-0000-0000-0000-000000000000"),
            kpi_name="__adhoc__",
            expression=adhoc_expression,
            kpi_type=None,
            target_type="expression" if adhoc_target_expression else (
                "static" if adhoc_target_value is not None else None
            ),
            target_value=adhoc_target_value,
            target_expression=adhoc_target_expression,
            direction=adhoc_direction,
            presentation_type=None,
            presentation_meta=body.presentation_meta,
            calc_agg_mode=body.calc_agg_mode,
            trend_period=body.trend_period or "month",
            trend_threshold=edit_settings.get("trend_threshold", 0.01),
            format_token=body.format_token,
            format_custom=body.format_custom,
            unit_label=body.unit_label,
            null_display_value=edit_settings.get("null_display_value", "N/A"),
            currency=await _kpi_currency(db, model, body.format_token),
        )

        # Evaluate value expression — capture the SQL sent to the gateway so the
        # builder's "Show SQL" preview can display the real executed statements.
        adhoc_sql_parts: list[str] = []
        # Bug-8449: collect the row-security rule ids the router applied so a
        # null value caused by a DENIAL is not reported as "no data".
        adhoc_security_rules: set[str] = set()
        # Bug-8569/Bug-8570: ONE evaluation context. It carries the semi-additive
        # reduction and the calendar/fiscal settings the SAVED KPI will use, so
        # the preview number is the number the product will serve, and the
        # target leg below is computed under the same rules as the value.
        value_leg_kwargs = dict(
            persona_id=effective_persona_id,
            time_column=adhoc_time_column,
            calendar_type=calendar_type,
            fiscal_year_start_month=fiscal_year_start_month,
            use_bound_calendar=use_bound_calendar,
            at_grain=body.at_grain,
            non_additive_agg=body.non_additive_agg,
            carry_forward=body.carry_forward,
            inner_agg=body.inner_agg,
            inner_grain=body.inner_grain,
            outer_agg=body.outer_agg,
            where_clause=adhoc_where,
            filter_where_clause=adhoc_filter_where,
            time_where_clause=adhoc_time_where,
            guided_formula_expression=adhoc_formula_expression,
            ti_type=adhoc_ti_type,
            ti_grain=adhoc_ti_grain,
            ti_n_periods=adhoc_ti_n_periods,
            base_expression=adhoc_base_expression,
            time_window_start_sql=adhoc_tw_start_sql,
            time_window_end_sql=adhoc_tw_end_sql,
            time_window_end_inclusive=adhoc_tw_end_inclusive,
            share_type=adhoc_share_type,
            share_dimension=adhoc_share_dimension,
            share_n=adhoc_share_n,
            filter_predicate_list=adhoc_filter_predicate_list,
            sql_sink=adhoc_sql_parts,
            timeout_s=_ADHOC_TIMEOUT_S,
        )
        if scoped_preview:
            # Use the same non-executing evaluation capture and router bind as
            # saved KPIs. The builder compiles against the model definition;
            # the caller's persona, CLS and filters are decided by the binder.
            for expression, leg_kwargs in (
                (adhoc_expression, value_leg_kwargs),
                (adhoc_target_expression, _target_leg_kwargs(value_leg_kwargs)),
            ):
                if not expression:
                    continue
                if not await _kpi_expression_binds_for_persona(
                    expression, model=model, bearer=bearer,
                    persona_id=effective_persona_id, measure_map=measure_map,
                    ctx=ctx, leg_kwargs=leg_kwargs, where_clause=adhoc_where,
                ):
                    raise HTTPException(status_code=403, detail="KPI expression is not available to this persona" if effective_persona_id else "KPI expression is not available to the requested fact-group scope")
                references = extract_kpi_references(expression)
                if references:
                    definitions, measures, served = await _kpi_visibility_rows(
                        db, model, require_publication=require_publication, draft_preview=draft_preview,
                    )
                    by_name = {item.name: item for item in definitions.values()}
                    for name in references:
                        referenced = by_name.get(name)
                        if referenced is None or not await _kpi_binds_for_persona(
                            referenced, db=db, model=model,
                            persona_id=effective_persona_id, bearer=bearer,
                            kpis_by_id=definitions, measures=measures, served_rows=served,
                            draft_preview=draft_preview, cache_verdict=not draft_preview,
                        ):
                            raise HTTPException(status_code=403, detail="KPI expression is not available to this persona" if effective_persona_id else "KPI expression is not available to the requested fact-group scope")
        if body.edit:
            # Scope binding decides visibility before the draft graph is checked.
            await _validate_prospective_kpi_dependencies(
                db, model_id, kpi, definition_patch, include_cycle_paths=not scoped_preview,
            )
        if adhoc_calendar_refusal is not None:
            raise HTTPException(status_code=400, detail=_KPICalendarRefused(str(adhoc_calendar_refusal)).label)
        try:
            source_time = await _capture_kpi_scope_time(
                adhoc_expression, adhoc_where, model_id, model.slug, adhoc_time_column, bearer,
                persona_id=effective_persona_id, security_sink=adhoc_security_rules,
                sql_sink=adhoc_sql_parts, timeout_s=_ADHOC_TIMEOUT_S,
            )
            if source_time is not None:
                adhoc_where = source_time.freeze(adhoc_where)
                adhoc_filter_where = source_time.freeze(adhoc_filter_where)
                adhoc_time_where = source_time.freeze(adhoc_time_where)
                if adhoc_filter_predicate_list:
                    adhoc_filter_predicate_list = [source_time.freeze(p) for p in adhoc_filter_predicate_list]
                value_leg_kwargs.update(
                    where_clause=adhoc_where,
                    filter_where_clause=adhoc_filter_where,
                    time_where_clause=adhoc_time_where,
                    filter_predicate_list=adhoc_filter_predicate_list,
                    source_time=source_time,
                )
        except (ValueError, RequestError) as exc:
            detail = exc.label if isinstance(exc, _SourceQueryError) else "The source could not resolve the KPI reference time."
            return _failed_evaluation(ctx.kpi_id, detail, adhoc_security_rules)
        value = await _evaluate_expression_via_sql(
            adhoc_expression, model_id, model.slug, bearer,
            measure_map, ctx,
            security_sink=adhoc_security_rules,
            **value_leg_kwargs,
        )
        # De-duplicate while preserving order (repeated period queries collapse).
        adhoc_compiled_sql = (
            "\n\n".join(dict.fromkeys(adhoc_sql_parts)) or None
        )
        if value is _TI_NO_TIME_DIMENSION:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Time-intelligence expression requires a time dimension — "
                    "pass time_dimension in the request or set one on the KPI"
                ),
            )
        if isinstance(value, _TIDecompositionFailed):
            raise HTTPException(status_code=400, detail=value.label)
        if value is _MODEL_NOT_DEPLOYED:
            raise HTTPException(
                status_code=400,
                detail=_MODEL_NOT_DEPLOYED_LABEL,
            )
        if value is _GUARD_REFUSED:
            # Bug-8568 (deep-review R6 finding 7): a REFUSAL only. R4 made
            # this branch fire for the whole overloaded _EVALUATION_ERROR,
            # which (a) made the Bug-8449 deny-all branch below unreachable
            # on this endpoint while /evaluate and batch still consulted the
            # sink -- the three-endpoint drift Bug-8449 existed to remove --
            # and (b) turned a 10s _ADHOC_TIMEOUT_S trip or a transient
            # router error on the builder preview into 'check your
            # expression', sending the modeller to debug a correct one.
            # A refusal is deterministic and IS about the definition, so a
            # 400 is right for it and wrong for everything else.
            #
            # Deep-review R4 finding 2: this branch used to accept
            # _EVALUATION_ERROR too and run the Python evaluator anyway, so
            # EVERY fail-closed in ``_evaluate_expression_via_sql`` -- the
            # Bug-6252 semi-additive refusals AND the F-017-22
            # ``has_ungrouped_window`` degenerate share/rank refusal, which
            # ad-hoc can absolutely reach since it passes share_type /
            # share_dimension / share_n -- was silently downgraded to "try
            # the un-guarded path" on the builder preview. A modeller then
            # sees a plausible number for exactly the case /evaluate and the
            # batch endpoint refuse to serve. Preview and serve must agree.
            raise HTTPException(
                status_code=400,
                detail=(
                    "This KPI cannot be evaluated as defined — check "
                    "the expression, the aggregation grain and the model "
                    "scope."
                ),
            )
        if value is _EVALUATION_ERROR or isinstance(value, _SourceQueryError):
            # Bug-8568 (deep-review R7 finding 1) -- REGRESSION GUARD, mine.
            #
            # R6 split the overloaded sentinel correctly and then routed the
            # EXECUTION-failure half into the Python fallback below. That
            # fallback resolves measures through ``_batch_get_measure_values``,
            # whose signature takes NO filter arguments at all: it can only
            # ever emit ``SELECT SUM("X") FROM "<model>"``. So the moment the
            # real, correctly-filtered query failed transiently, the endpoint
            # re-answered the question with a DIFFERENT, unfiltered one and
            # returned it at HTTP 200. Verified end-to-end: a ratio KPI
            # filtered to EMEA (220/11 = 20.0) came back as 10.00, the
            # all-regions number, with no warning -- and the modeller saves
            # the KPI on that basis. Worse than the message problem R6 set out
            # to fix.
            #
            # A failed run must never be answered by a different query. Say so
            # honestly instead, and keep the Bug-8449 deny-all label ahead of
            # the generic message so a row-security refusal is not reported as
            # an outage.
            if row_security_denied_all(adhoc_security_rules):
                return _stamp_row_security_restriction(
                    KPIEvaluateResponse(
                        kpi_id=None,
                        value=None,
                        status_label=ROW_SECURITY_RESTRICTED_LABEL,
                        row_security_restricted=True,
                    ),
                    adhoc_security_rules,
                )
            raise HTTPException(
                status_code=503,
                detail=value.label if isinstance(value, _SourceQueryError) else (
                    "The KPI query could not be run just now (the source or "
                    "query service did not respond in time). The definition "
                    "itself may be fine — try the preview again."
                ),
            )
        python_value = value is _COMPILER_UNSUPPORTED
        adhoc_kpi_cache = None
        target_failures: list[str] = []
        if python_value:
            # F-017-09: the wizard preview falls back to the Python evaluator;
            # _result_to_response marks evaluation_path="python" on the response.
            ref_names = extract_measure_names(adhoc_expression, include_time_intelligence=False)
            try:
                mv_cache = await _batch_get_measure_values(
                    model_id, list(ref_names), bearer, model.slug, measure_map,
                    persona_id=effective_persona_id,
                    security_sink=adhoc_security_rules,
                    where_clause=adhoc_where,
                )
            except _ModelNotDeployedError as exc:
                raise HTTPException(
                    status_code=400,
                    detail=_MODEL_NOT_DEPLOYED_LABEL,
                ) from exc
            except _SourceQueryError as exc:
                return _failed_evaluation(ctx.kpi_id, exc.label, adhoc_security_rules)
            dependency_failures: list[str] = []
            adhoc_kpi_cache = await _resolve_referenced_kpi_values(
                adhoc_expression, db, model, bearer, measure_map,
                persona_id=effective_persona_id, compiled_request_filters=compiled_request_filters,
                require_publication=require_publication, draft_preview=draft_preview,
                security_sink=adhoc_security_rules, failure_sink=dependency_failures,
                target_expression=adhoc_target_expression, target_failures=target_failures,
            )
            if failure := _dependency_failure_response(ctx.kpi_id, dependency_failures, adhoc_security_rules):
                return failure
            provider = _build_measure_provider(
                model_id, model.slug, bearer, measure_map,
                measure_value_cache=mv_cache,
                kpi_value_cache=adhoc_kpi_cache or None,
                persona_id=effective_persona_id,
                security_sink=adhoc_security_rules,
                where_clause=adhoc_where,
                ti_evaluator=_build_ti_evaluator(
                    model_id, model.slug, bearer, measure_map,
                    persona_id=effective_persona_id,
                    time_column=adhoc_time_column,
                    calc_agg_mode=body.calc_agg_mode,
                    fiscal_year_start_month=fiscal_year_start_month,
                    calendar_type=calendar_type if use_bound_calendar else None,
                    filter_where_clause=adhoc_filter_where,
                    time_window_start_sql=adhoc_tw_start_sql,
                    time_window_end_sql=adhoc_tw_end_sql,
                    time_window_end_inclusive=adhoc_tw_end_inclusive,
                    source_time=source_time,
                    sql_sink=adhoc_sql_parts,
                    timeout_s=_ADHOC_TIMEOUT_S,
                    security_sink=adhoc_security_rules,
                ) if adhoc_time_column else None,
            )
            try:
                value = await _evaluate_python_expression(adhoc_expression, ctx, provider)
            except _ModelNotDeployedError as exc:
                raise HTTPException(status_code=400, detail=_MODEL_NOT_DEPLOYED_LABEL) from exc
            if isinstance(value, KPIEvaluateResponse):
                return _stamp_row_security_restriction(value, adhoc_security_rules)

        # Evaluate target — same filter/time scope as the value (F-017-14).
        # Use adhoc_target_expression (which carries the builder-compiled target
        # when a business_definition was provided), not the raw body field;
        # otherwise the preview shows no target/status for KPIs whose saved form
        # will have one. Static builder targets fall back to adhoc_target_value.
        target = ctx.target_value
        if adhoc_target_expression and not target_failures:
            # Bug-8569: same context as the value leg, minus the value
            # expression's own decomposition/share metadata.
            target = await _evaluate_expression_via_sql(
                adhoc_target_expression, model_id, model.slug, bearer,
                measure_map, ctx,
                security_sink=adhoc_security_rules,
                **_target_leg_kwargs(value_leg_kwargs),
            )
            if target is _MODEL_NOT_DEPLOYED:
                raise HTTPException(
                    status_code=400,
                    detail=_MODEL_NOT_DEPLOYED_LABEL,
                )
            if isinstance(target, _KPIPeriodRefused):
                raise HTTPException(status_code=400, detail=target.target_label)
            if isinstance(target, _SourceQueryError):
                target_failures.append(target.target_label)
            elif target is _TI_NO_TIME_DIMENSION or _is_evaluation_failure(target):
                ctx.target_query_failed = True
                target = None
            elif target is _COMPILER_UNSUPPORTED:
                if python_value:
                    target_kpi_cache = adhoc_kpi_cache
                    target_ti_evaluator = provider.evaluate_time_intelligence
                else:
                    target_kpi_cache = await _resolve_referenced_kpi_values(
                        adhoc_target_expression, db, model, bearer, measure_map,
                        persona_id=effective_persona_id, compiled_request_filters=compiled_request_filters,
                        require_publication=require_publication, draft_preview=draft_preview,
                        security_sink=adhoc_security_rules, failure_sink=target_failures,
                    )
                    target_ti_evaluator = _build_ti_evaluator(
                        model_id, model.slug, bearer, measure_map,
                        persona_id=effective_persona_id, time_column=adhoc_time_column,
                        calc_agg_mode=body.calc_agg_mode, fiscal_year_start_month=fiscal_year_start_month,
                        calendar_type=calendar_type if use_bound_calendar else None,
                        filter_where_clause=adhoc_filter_where,
                        time_window_start_sql=adhoc_tw_start_sql,
                        time_window_end_sql=adhoc_tw_end_sql,
                        time_window_end_inclusive=adhoc_tw_end_inclusive,
                        source_time=source_time,
                        sql_sink=adhoc_sql_parts, timeout_s=_ADHOC_TIMEOUT_S,
                        security_sink=adhoc_security_rules,
                    ) if adhoc_time_column else None
                if not target_failures:
                    try:
                        target_measure_cache = await _batch_get_measure_values(
                            model_id, extract_measure_names(adhoc_target_expression, include_time_intelligence=False),
                            bearer, model.slug,
                            measure_map, persona_id=effective_persona_id, security_sink=adhoc_security_rules,
                            where_clause=adhoc_where,
                        )
                    except _ModelNotDeployedError as exc:
                        raise HTTPException(status_code=400, detail=_MODEL_NOT_DEPLOYED_LABEL) from exc
                    except _SourceQueryError as exc:
                        target_failures.append(exc.target_label)
                    except (ValueError, RequestError) as exc:
                        log.warning("KPI preview target measure prefetch failed: %s", exc)
                        target_failures.append(_TARGET_QUERY_FAILED_LABEL)
                if not target_failures:
                    target_provider = _build_measure_provider(
                        model_id, model.slug, bearer, measure_map,
                        measure_value_cache=target_measure_cache, kpi_value_cache=target_kpi_cache,
                        persona_id=effective_persona_id, security_sink=adhoc_security_rules,
                        where_clause=adhoc_where, ti_evaluator=target_ti_evaluator,
                    )
                    try:
                        target = await _evaluate_python_target(
                            adhoc_target_expression, ctx, target_provider,
                        )
                    except _ModelNotDeployedError as exc:
                        raise HTTPException(
                            status_code=400,
                            detail=_MODEL_NOT_DEPLOYED_LABEL,
                        ) from exc
                    if isinstance(target, KPIEvaluateResponse):
                        target_failures.append(_child_error_reason(target) or _TARGET_QUERY_FAILED_LABEL)
        if target_failures:
            target = None
            ctx.target_query_failed = True
        value_str = value_str_if_needed(kpi_number(value, source=False))
        value = _sanitize_float(value)
        target = _sanitize_float(target)

        meta = body.presentation_meta or {}
        adhoc_eval_type = meta.get("evaluation_type", "percentage_of_target")
        _adhoc_colorblind = bool(meta.get("colorblind", False))  # Bug-7240
        # Bug-8488: ``threshold_preset`` was an ACCEPTED-BUT-UNWIRED field. A
        # request with value 1, target 2 and ``threshold_preset=standard_4_band``
        # came back "Off Target" — the DEFAULT preset's verdict — instead of the
        # requested preset's "Critical", so the builder preview showed a band the
        # saved KPI would not use. Explicit ``presentation_meta.bands`` still win
        # (they are the more specific instruction).
        _preset_bands = None
        if body.threshold_preset:
            if body.threshold_preset not in list_presets():
                # ``get_preset_bands`` silently substitutes standard_3_band for
                # an unknown name, which would score the preview against bands
                # the caller never asked for. Reject instead.
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Unknown threshold_preset '{body.threshold_preset}'. "
                        f"Must be one of: {sorted(list_presets())}."
                    ),
                )
            _preset_bands = serialize_bands(
                get_preset_bands(body.threshold_preset, colorblind=_adhoc_colorblind)
            )
        bands = meta.get("bands") or _preset_bands
        failure_reason = target_failures[0] if target_failures else (
            _TARGET_QUERY_FAILED_LABEL if ctx.target_query_failed else None
        )
        peer_values = None
        historical_values = []
        if adhoc_eval_type == "percentile_rank" and value is not None:
            try:
                peer_values = await _resolve_peer_values(
                    adhoc_expression, meta, model_id, model.slug, bearer, effective_persona_id,
                    measure_map=measure_map, security_sink=adhoc_security_rules,
                    calc_agg_mode=ctx.calc_agg_mode, where_clause=adhoc_where,
                    filter_predicates=adhoc_filter_predicate_list, time_window_where=adhoc_time_where,
                    value_leg=value_leg_kwargs,
                )
            except KpiEvaluationError as exc:
                failure_reason = failure_reason or str(exc)
        if (
            adhoc_eval_type == "z_score" and value is not None and edited_kpi is not None
            and await _kpi_history_available(
                db, model_id=model_id, persona_id=effective_persona_id, kpi=edited_kpi,
                request_filtered=bool(body.filters),
            )
            and await _kpi_visible_for_evaluation(
                edited_kpi, db=db, model=model, persona_id=effective_persona_id, bearer=bearer,
            )
        ):
            historical_values = [
                float(observation)
                for observation in await _load_scoring_history(db, edited_kpi.id, datetime.now(timezone.utc))
            ]
        status_fields = _kpi_status_fields(
            ctx, value, target, historical_values, peer_values, bands=bands,
        )

        # Bug-8449 / Bug-8427: a null value caused by the row-security deny-all
        # coverage predicate is a GOVERNANCE outcome, not missing data. Report
        # it explicitly instead of letting the preview render "N/A" with no
        # explanation. The value itself stays None — that IS the correct value
        # for a caller entitled to zero rows — so no number changes here.
        # Bug-8449 (Codex gate finding 3): no ``value is None`` gate — a
        # deny-all COUNT returns 0, not NULL. The response is assembled normally
        # and then redacted wholesale by the shared helper at the return, so the
        # ad-hoc preview can never show a scalar the caller may not see.

        # Trend (no prior value in ad-hoc)
        tr = evaluate_trend(value, None, threshold=ctx.trend_threshold, direction=ctx.direction, target=target)

        presentation = KpiPresentation(ctx.format_token, ctx.format_custom, ctx.unit_label, ctx.currency)
        formatted_value = presentation.render(value, null_display_value=ctx.null_display_value)
        formatted_target = presentation.render(target) if target is not None else None
        abs_var, pct_var = format_variance(
            value, target, format_token=ctx.format_token, direction=ctx.direction, currency=ctx.currency,
        )

        # F-017-26: a live sparkline for the preview. Unsaved KPIs have no
        # snapshots, so build a real per-period series from a single grouped
        # time-series query when a time dimension is available. Returns None
        # (honest No-Data, never a wrong number) when not computable.
        adhoc_trend_series = None if python_value else await _build_adhoc_trend_series(
            adhoc_expression, model_id, model.slug, bearer, measure_map, ctx,
            time_column=adhoc_time_column,
            trend_period=body.trend_period,
            calendar_type=calendar_type,
            fiscal_year_start_month=fiscal_year_start_month,
            use_bound_calendar=use_bound_calendar,
            filter_where_clause=adhoc_filter_where,
            time_where_clause=adhoc_time_where,
            n_periods=edit_settings.get(
                "trend_sparkline_periods", (body.presentation_meta or {}).get("trend_sparkline_periods", 12),
            ),
            persona_id=effective_persona_id,
            at_grain=body.at_grain,
            non_additive_agg=body.non_additive_agg,
            carry_forward=body.carry_forward,
            inner_agg=body.inner_agg,
            inner_grain=body.inner_grain,
            outer_agg=body.outer_agg,
            sql_sink=adhoc_sql_parts,
            timeout_s=_ADHOC_TIMEOUT_S,
            security_sink=adhoc_security_rules,
        )
        # Refresh the compiled-SQL surface so the preview's "Show SQL" panel
        # exposes every statement this request actually ran, in execution order
        # and de-duped. Bug-8569 put the TARGET leg on the same sql_sink as the
        # value, so this must refresh unconditionally: gating it on the
        # sparkline hid the target query whenever no series was produced.
        adhoc_compiled_sql = "\n\n".join(dict.fromkeys(adhoc_sql_parts)) or None

        elapsed = int((_time.monotonic_ns() - start_ms) / 1_000_000)

        _adhoc_resp = KPIEvaluateResponse(
            kpi_id=ctx.kpi_id,
            evaluation_path="python" if python_value else "sql",
            fallback_reason=_PYTHON_FALLBACK_REASON if python_value else None,
            value=value,
            value_str=value_str,
            target=target,
            **status_fields,
            trend=tr.trend,
            trend_label=tr.trend_label,
            trend_pct=tr.trend_pct,
            trend_pct_normalised=tr.trend_pct_normalised,  # Bug-7238
            formatted_value=formatted_value,
            formatted_target=formatted_target,
            formatted_variance=abs_var,
            formatted_percentage_variance=pct_var,
            compiled_expression=adhoc_compiled_expression,
            compiled_scope=adhoc_compiled_scope,
            compiled_sql=adhoc_compiled_sql,
            goal=target,
            formatted_goal=formatted_target,
            trend_series=adhoc_trend_series,
            evaluation_ms=elapsed,
        )
        if failure_reason is not None:
            _record_evaluation_failure(_adhoc_resp, failure_reason)
        # Bug-8449: single redaction point covering the preview result.
        return _stamp_row_security_restriction(_adhoc_resp, adhoc_security_rules)

    raise HTTPException(status_code=500, detail="DB session exhausted")


# Bug-7774: extract the inner viewer-check function from require_role so the
# composite dependency below can delegate to it for human/embed users without
# going through a second Depends resolution layer.
_viewer_role_check = require_role("viewer", embed_capability="query").dependency


async def _require_viewer_or_kpi_service_scope(
    request: Request,
    project_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
) -> None:
    """Bug-7774: composite dependency that allows either a human/embed viewer
    OR a service token carrying ``SCOPE_KPI_EVALUATE``. Without this, the
    Auth-RR-01 fix that blocks service tokens from human RBAC paths also
    blocks the scheduler's KPI-snapshot sweep from calling evaluate-batch.
    """
    if isinstance(current_user, CurrentServiceUser):
        # Service tokens bypass human RBAC entirely — they must carry
        # the KPI evaluate scope.  Fail closed for any other scope.
        scopes = getattr(current_user, "service_scopes", None) or []
        if SCOPE_KPI_EVALUATE in scopes:
            return
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Service token does not carry KPI evaluate scope",
        )
    # Human / embed user: delegate to the standard viewer role check.
    await _viewer_role_check(request, project_id, current_user)


@router.post(
    "/evaluate-batch",
    response_model=KPIBatchResponse,
    dependencies=[Depends(_require_viewer_or_kpi_service_scope)],
)
async def evaluate_batch(
    project_id: UUID,
    model_id: UUID,
    body: KPIBatchRequest,
    request: Request,
    persona_id: UUID | None = Query(default=None),
    deployed_only: bool = Query(
        default=True,
        description=(
            "Evaluate DEPLOYED definitions only (Bug-9881). Default true, for "
            "the same reason as the single-KPI route: every batch consumer "
            "(Excel pane, SPA scorecard, gateway, snapshot sweep) serves "
            "numbers, so an undeployed model yields withheld results rather "
            "than live editor drafts."
        ),
    ),
    current_user: CurrentUser = Depends(
        require_capability_or_service_scope("query", SCOPE_KPI_EVALUATE)
    ),
    query_scope: Annotated[None, Depends(_requested_kpi_scope)] = None,
    expected_deploy_epoch: Annotated[int | None, Query(ge=0)] = None,
) -> KPIBatchResponse:
    """Evaluate multiple KPIs in a single request (see ``_evaluate_batch``).

    Bug-9453: the request's model parameters (``body.session_vars``) scope
    every query of this evaluation and are reset when it ends.
    """
    token = _kpi_session_vars.set(
        dict(body.session_vars) if body.session_vars else None
    )
    try:
        return await _evaluate_batch(
            project_id, model_id, body, request,
            persona_id=persona_id, deployed_only=deployed_only,
            current_user=current_user,
            expected_deploy_epoch=expected_deploy_epoch,
        )
    finally:
        _kpi_session_vars.reset(token)


async def _evaluate_batch(
    project_id: UUID,
    model_id: UUID,
    body: KPIBatchRequest,
    request: Request,
    *,
    persona_id: UUID | None,
    deployed_only: bool,
    current_user: CurrentUser,
    expected_deploy_epoch: int | None = None,
) -> KPIBatchResponse:
    """Evaluate multiple KPIs in a single request.

    Handles composite KPIs by evaluating children first (topological order)
    and feeding cached results into composite score calculation.
    """
    import time as _time
    start_ms = _time.monotonic_ns()
    # The Model Builder, the one caller allowed to clear the flag, evaluates
    # the live definitions it is editing; consumption calls are served the
    # deployed ones.
    draft_preview = not deployed_only

    async with asynccontextmanager(get_tenant_db)(current_user.tenant_id) as db:
        model = await db.get(Model, model_id)
        if model is None:
            raise HTTPException(status_code=404, detail="Model not found")
        expected_deployment = _admit_kpi_deployment(model, expected_deploy_epoch)

        # Bug-7982 completion round (wrong-number stamp-timing): capture the
        # deploy pointer/epoch NOW — at the very start of evaluation, before any
        # served definition is resolved or any KPI is evaluated — and thread it
        # UNCHANGED into ``_upsert_kpi_latest_batch`` at the end of this request.
        # A revert can commit and bump ``deploy_epoch`` WHILE this evaluation is
        # in flight (measure/dimension resolution below can call out to the
        # query-router); the values this request computes are evaluated under
        # THIS (already in-memory, unaffected by a later commit) definition, so
        # the write must be stamped with the epoch that was current when
        # evaluation STARTED, never a value re-read fresh from the DB at write
        # time (which could already reflect the concurrent revert).
        _eval_version_id_at_start = getattr(model, "deployed_version_id", None)
        _eval_epoch_at_start = int(getattr(model, "deploy_epoch", 0) or 0)
        _batch_data_epoch = int(getattr(model, "data_epoch", 0) or 0)
        # R6 findings 1/7/8 (within-epoch ordering marker): captured once when the
        # evaluation begins, before any source read. Sourced from the DB SERVER
        # clock (``clock_timestamp()``) so ALL writers — this handler, the sweep's
        # own _upsert_kpi_latest, and the post-deploy trigger — order by one
        # monotonic clock, immune to cross-process wall-clock skew (#8). When the
        # internal-service sweep supplies its own marker, honour it so the sweep's
        # write shares this handler's marker and is not falsely suppressed (#7).
        # Only an internal-service publish call (the sweep / post-deploy trigger)
        # ever writes kpi_latest, so only it needs the ordering marker. A regular
        # user render never publishes — leave its marker None (no extra DB query).
        # Bug-9524: the rotating internal marker is a transport/rate-limit
        # signal, not publication authority.  A model-wide ``kpi_latest``
        # write is allowed only for the real typed KPI service principal, on
        # the two-hop scopes that authorize model-service evaluation and its
        # query-router execution, with a valid marker and no request slice.
        # Keep this one decision for both ordering-marker allocation and the
        # final write gate: a filtered or human request must still return its
        # correctly scoped response, but must never allocate/publish a global
        # ordering marker or durable model-wide value.
        _service_scopes = set(
            getattr(current_user, "service_scopes", None) or []
        )
        _internal_kpi_call = isinstance(current_user, CurrentServiceUser) and (
            is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER))
        )
        if (
            isinstance(current_user, CurrentServiceUser)
            and current_user.kpi_model_id is not None
            and not _internal_kpi_call
        ):
            raise HTTPException(status_code=403, detail="KPI model grant requires internal service context")
        # Resolve before allocating a publication marker. The router receives
        # the same signed, model-bound service token for every bind and query.
        persona = await resolve_effective_persona(
            db, current_user=current_user, model_id=model_id,
            requested_persona_id=persona_id,
        )
        effective_persona_id: str | None = str(persona.id) if persona else None
        _publish_authority = (
            _internal_kpi_call
            and bool(getattr(current_user, "service_principal", None))
            and {
                SCOPE_KPI_EVALUATE,
                SCOPE_KPI_QUERY_EXECUTE,
            }.issubset(_service_scopes)
            and not body.filters
            # Bug-9453: a parameter-scoped value is a request slice too; it
            # must never become the model-wide kpi_latest value.
            and not body.session_vars
            and expected_deployment is None
            and not _kpi_transport_scope()
        )
        _kpi_history_service_authority.set(_publish_authority and persona_id is None)
        # R7 finding 2: the ordering token is now a strictly-increasing DB
        # sequence value (``eval_generation``), not the non-unique
        # ``clock_timestamp()``. Both are allocated in ONE round-trip at
        # evaluation start; the timestamp stays as metadata / fallback order.
        if _publish_authority:
            # The clamp rules (and why a caller-supplied token must be bounded at
            # all) live in ``shared/db/kpi_eval_generation.clamp_supplied_marker``
            # so they are testable without the full request stack — R7 review
            # round 1, finding 6.
            _eval_started_at, _eval_generation = clamp_supplied_marker(
                body.eval_started_at,
                body.eval_generation,
                await allocate_kpi_eval_marker(db),
            )
        else:
            _eval_started_at = None
            _eval_generation = None

        # F-017-01 / F-013-04: evaluate-batch produces the KPILatest rows that
        # JDBC $KPIs serves and drives the scorecard. For a DEPLOYED model, every
        # KPI's DEFINITION must come from the deployed snapshot (governance
        # overlaid from live); an undeployed edit must not change a served /
        # published KPI. Build a served-definition map keyed by KPI id once, then
        # substitute it wherever a live KPI is loaded below. An undeployed model
        # keeps the live drafts for builder evaluation. ``_batch_data_epoch``
        # anchors the batch cache keys to the model data-freshness epoch (F-017-03).
        _served_by_id = await _evaluation_served_kpis(db, model, draft_preview=draft_preview)
        _batch_deployed = _served_by_id is not None
        _served_version_tag: str | None = None
        if _batch_deployed:
            # opus5 completion-round R2 (finding 8.1): derive this cache-key tag
            # from the SAME captured _eval_version_id_at_start/_eval_epoch_at_start
            # above, never by re-reading ``model`` again here. Today this is a
            # second read of an unchanged in-memory attribute, so it is harmless —
            # but it is a second, independent read of the exact quantity this
            # round centralised specifically to eliminate that pattern. If a
            # future change ever adds a ``db.commit()``/``db.refresh(model)``
            # between the capture above and here, THIS line would silently pick
            # up a NEW epoch while the cached values were computed under the OLD
            # definition — a wrong number served from the batch cache, and a
            # SILENT one (unlike the fail-closed kpi_latest path).
            _served_version_tag = (
                f"{_eval_version_id_at_start}:{_eval_epoch_at_start}"
            )

        def _served(live_kpi: KPI) -> KPI | None:
            """Return the served definition for a live KPI.

            For a consumption call on a deployed model, the snapshot-pinned
            definition (or None when the KPI id is absent from the deployed
            version — withheld). An undeployed model has no serving authority,
            so a consumption call withholds it (Bug-9881). The builder, which
            opts out, gets the live draft.
            """
            if not _batch_deployed:
                return None if deployed_only else live_kpi
            return _served_by_id.get(live_kpi.id)

        bearer = (
            forward_user_token(current_user)
        )

        # Load measures once for all KPIs. Bug-10266: for a deployed model
        # every served definition names deployed fields, so they come from
        # the deployed snapshot, never the live draft.
        _batch_served = await _kpi_served_rows(db, model if _batch_deployed else None)
        measure_map = {m.name: m for m in await _kpi_measure_rows(db, model_id, _batch_served)}

        # Load all requested KPIs in a single query (F-23 fix: eliminates N+1)
        # F-017-12 / Bug-8728: effective binding, not coarse token role. Service
        # principals (gateway BI surfaces) resolve to non-privileged here, so
        # only snapshot-published KPIs pass the consumer gate below.
        is_privileged = await caller_has_role(
            db, current_user, project_id, "modeler", model_id,
        )
        if not deployed_only and not is_privileged:
            raise HTTPException(status_code=404, detail="KPI not found")
        requested_ids = set(body.kpi_ids)
        kpi_query = select(KPI).where(
            KPI.id.in_(list(requested_ids)),
            KPI.model_id == model_id,
        )
        kpi_result = await db.execute(kpi_query)
        kpi_objs: dict[UUID, KPI] = {}
        withheld_ids: set[UUID] = set()
        for kpi in kpi_result.scalars().all():
            # F-017-01: substitute the deployed-snapshot definition (withheld =>
            # skip) before persona filtering, so the visibility decision runs on
            # the served definition.
            served = _served(kpi)
            if served is None:
                continue
            kpi = served
            if deployed_only and not _kpi_published_for_consumption(kpi, model):
                continue
            # Persona filtering: skip KPIs referencing excluded measures/dims
            if not await _kpi_visible_for_evaluation(
                kpi, db=db, model=model, persona_id=effective_persona_id,
                bearer=bearer, require_publication=deployed_only,
                draft_preview=draft_preview,
            ):
                withheld_ids.add(kpi.id)
                continue
            kpi_objs[kpi.id] = kpi

        reference_ids = await _load_kpi_evaluation_dependencies(
            db, model, bearer, kpi_objs, served_by_id=_served_by_id if _batch_deployed else None,
            persona_id=effective_persona_id, require_publication=deployed_only,
            draft_preview=draft_preview, withheld_ids=withheld_ids,
        )
        graph, name_to_kpi, children_by_parent = _build_kpi_evaluation_graph(kpi_objs, reference_ids)
        result_map: dict[UUID, KPIEvaluateResponse] = {}

        async def finish_batch() -> KPIBatchResponse:
            if expected_deployment is not None:
                await _require_current_kpi_deployment(db, model_id, expected_deployment)
            # Report the ordered write outcome so the deploy retry clears its
            # outbox only after publication. Caller-scoped values never publish.
            outcome: KpiPublishOutcome | None = None
            if _publish_authority and effective_persona_id is None and _batch_deployed:
                outcome = await _upsert_kpi_latest_batch(
                    db, model_id, kpi_objs, result_map,
                    eval_version_id=_eval_version_id_at_start,
                    eval_epoch=_eval_epoch_at_start,
                    eval_data_epoch=_batch_data_epoch,
                    eval_started_at=_eval_started_at,
                    eval_generation=_eval_generation,
                )
            return KPIBatchResponse(
                results=[
                    result_map[kpi_id] if kpi_id in result_map
                    else KPIEvaluateResponse(kpi_id=kpi_id, withheld=True)
                    for kpi_id in body.kpi_ids
                ],
                evaluation_ms=int((_time.monotonic_ns() - start_ms) / 1_000_000),
                kpi_latest_published=None if outcome is None else outcome.succeeded,
                kpi_latest_failed=0 if outcome is None else outcome.failed,
                kpi_latest_persisted=0 if outcome is None else outcome.persisted,
                kpi_latest_suppressed=0 if outcome is None else outcome.suppressed,
            )

        # Bug-7226: wire the evaluation cache into the batch path so repeated
        # scorecard renders within the TTL window do not re-execute every KPI's
        # SQL.  The same authorization-scoped key components as the single
        # /evaluate endpoint are used (tenant, model, kpi_id, user, persona).
        _batch_cache = get_kpi_cache()
        _batch_outer_cache_allowed = not _publish_authority and _batch_outer_cache_allowed_for_request(
            body.filters,
            effective_persona_id,
            await _kpi_outer_cache_allowed(db, model_id),
            body.session_vars,
        )
        if _batch_outer_cache_allowed:
            _batch_outer_cache_allowed = not _has_cross_model_measure(
                list(measure_map.values())
            )
        _batch_cache_definition_versions: dict[UUID, str] = {}
        if _batch_outer_cache_allowed:
            publication_markers = {}
            if _batch_deployed and kpi_objs:
                # This durable outcome is shared by every replica. Carry the
                # marker through recovery so a successful retry cannot bring
                # back a cache entry computed before a recorded failure.
                publication_rows = await db.execute(
                    select(
                        KPILatest.kpi_id, KPILatest.eval_generation,
                        KPILatest.eval_started_at, KPILatest.evaluated_at,
                        KPILatest.evaluation_failed,
                    ).where(
                        KPILatest.model_id == model_id,
                        KPILatest.kpi_id.in_(tuple(kpi_objs)),
                    )
                )
                publication_markers = {
                    kpi_id: (generation, started_at, evaluated_at, failed)
                    for kpi_id, generation, started_at, evaluated_at, failed in publication_rows.all()
                }
            # Composite children are loaded later for scoring and are not
            # guaranteed to be part of ``kpi_objs``. Cache identity must still
            # include their stable ownership edges, so fingerprint against the
            # current authoritative model set rather than only requested nodes.
            # Snapshot definitions supply the deployed graph; their live
            # governance overlay carries current publication state. Draft
            # evaluations use current model rows as before.
            cache_kpis_by_id = _served_by_id if _batch_deployed else kpi_objs
            if not _batch_deployed and any(
                kpi.kpi_type == "composite" for kpi in kpi_objs.values()
            ):
                cache_kpi_rows = await db.execute(
                    select(KPI).where(KPI.model_id == model_id)
                )
                cache_kpis_by_id = {
                    candidate.id: candidate
                    for candidate in cache_kpi_rows.scalars().all()
                }
            cache_kpis_by_name = {
                candidate.name: candidate
                for candidate in cache_kpis_by_id.values()
            }
            for batch_kpi in kpi_objs.values():
                batch_key = _kpi_cache_key_components(batch_kpi)
                dependency_version = _kpi_dependency_cache_version(
                    batch_kpi, cache_kpis_by_name,
                    cache_kpis_by_id, batch_key[3],
                    include_publication=_batch_deployed,
                )
                _batch_cache_definition_versions[batch_kpi.id] = (
                    f"{_served_version_tag}:{dependency_version}:{publication_markers.get(batch_kpi.id)}"
                    if _batch_deployed else dependency_version
                )

        def cache_key(kpi: KPI) -> dict:
            mode, filters, time_context, definition = _kpi_cache_key_components(kpi)
            return {
                "tenant_id": current_user.tenant_id,
                "model_id": model_id,
                "kpi_id": kpi.id,
                "calc_agg_mode": mode,
                "filters": filters,
                "time_context": time_context,
                "user_id": current_user.user_id,
                "persona_id": effective_persona_id,
                "definition_version": _batch_cache_definition_versions.get(kpi.id, definition),
                "data_epoch": _batch_data_epoch,
            }

        evaluation_generation = object()

        def cache_result(kpi: KPI, response: KPIEvaluateResponse) -> None:
            if _batch_outer_cache_allowed:
                _batch_cache.put(
                    value=response, generation=evaluation_generation, **cache_key(kpi),
                )

        cached_responses: dict[UUID, KPIEvaluateResponse] = {}
        if _batch_outer_cache_allowed:
            cached_generations: dict[UUID, object | None] = {}
            for kpi in kpi_objs.values():
                cached = _batch_cache.get_entry(**cache_key(kpi))
                if cached is not None:
                    cached_responses[kpi.id] = cached.value
                    cached_generations[kpi.id] = cached.generation

            # Related values can be reused only if they still come from the
            # same batch. This applies to kpi() value and target references
            # as well as composite scoring.
            refresh_names: set[str] = set()
            for name, node in graph.items():
                generation = cached_generations.get(node.kpi_id)
                if generation is None and kpi_objs[node.kpi_id].kpi_type == "composite":
                    refresh_names.add(name)
                if any(
                    generation is None or cached_generations.get(graph[dep].kpi_id) is not generation
                    for dep in node.depends_on if dep in graph
                ):
                    refresh_names.add(name)
            if refresh_names:
                for name in connected_kpi_names(graph, refresh_names):
                    cached_responses.pop(graph[name].kpi_id, None)

        # Bug-5252: compile request-level filters into SQL predicates so they
        # are forwarded to _evaluate_single_kpi alongside the per-KPI
        # business-definition filters.  Load the model's parameter defaults
        # so parameter-mode filters resolve correctly (mirrors the single-
        # evaluate path which compiles at save time with real defaults).
        compiled_request_filters = await _compile_kpi_request_filters(db, model, model_id, body.filters, use_deployed=not draft_preview,
        )

        result_map = await _evaluate_kpi_graph(
            db, model, bearer, measure_map, kpi_objs, graph, name_to_kpi, children_by_parent,
            effective_persona_id=effective_persona_id,
            compiled_request_filters=compiled_request_filters,
            request_filtered=bool(body.filters),
            draft_preview=draft_preview, served_rows=_batch_served,
            cached_responses=cached_responses, cache_result=cache_result,
        )

        return await finish_batch()

    raise HTTPException(status_code=500, detail="DB session exhausted")


# _kpi_latest_value_tuple and _upsert_kpi_latest_batch extracted to
# kpi_latest.py (Bug-7219); imported above.


async def _evaluate_single_kpi(
    kpi: KPI,
    db,
    model_id: UUID,
    model_slug: str,
    bearer: str,
    provider: MeasureValueProvider,
    measure_map: dict | None = None,
    persona_id: str | None = None,
    request_filter_predicates: list[str] | None = None,
    security_sink: set[str] | None = None,
    *,
    model=None,
    draft_preview: bool = False,
    served_rows: ServedSemanticRows | None = None,
    target_failure_reason: str | None = None,
) -> KPIEvaluateResponse:
    """Evaluate a single KPI and return a response object.

    Bug-10266: *served_rows* are the deployed measures/dimensions behind a
    served definition (the same authority as *measure_map*). When omitted for
    a deployed *model* they are loaded from its snapshot; an undeployed model
    evaluates its draft.

    Tries the SQL compiler path first (faster, single query) and falls
    back to the Python evaluator if the expression can't be compiled.

    The caller supplies the already evaluated references for both expressions.
    """
    ctx = await _build_evaluation_context(kpi, db, model_id, model=model)
    batch_security_rules = security_sink if security_sink is not None else set()

    # Extract business-definition WHERE clauses
    batch_bd_where: str | None = None
    batch_bd_filter_where: str | None = None
    batch_bd_time_where: str | None = None
    batch_formula_expression: str | None = None
    batch_ti_type: str | None = None
    batch_ti_grain: str | None = None
    batch_ti_n_periods: int | None = None
    batch_base_expression: str | None = None
    batch_tw_start_sql: str | None = None
    batch_tw_end_sql: str | None = None
    batch_tw_end_inclusive = False
    batch_share_type: str | None = None
    batch_share_dimension: str | None = None
    batch_share_n: int | None = None
    batch_filter_predicate_list: list[str] | None = None
    batch_bd = getattr(kpi, "business_definition", None)
    try:
        dimension_id = _calculation_time_dimension_id(batch_bd, kpi.time_dimension_id)
    except KPIUnsupportedCalendarError as exc:
        return _KPICalendarRefused(str(exc)).window_response(kpi, batch_security_rules)
    if served_rows is None and getattr(model, "deployed_version_id", None) is not None and not draft_preview:
        served_rows = await _kpi_served_rows(db, model)
    time_column = await _resolve_time_column(db, dimension_id, model_id, served_rows)
    if batch_bd and dimension_id and time_column is None:
        return _KPICalendarRefused(_GUIDED_DATE_DIMENSION_REQUIRED).window_response(kpi, batch_security_rules)
    try:
        calendars = await _kpi_calendars(
            db, model, batch_bd, served_rows, draft_preview, calculation_dimension_id=dimension_id,
        )
    except KPIUnsupportedCalendarError as exc:
        return _KPICalendarRefused(str(exc)).window_response(kpi, batch_security_rules)
    use_bound_calendar = str(dimension_id) in calendars
    if batch_bd and isinstance(batch_bd, dict):
        try:
            compiled_scope = await _business_scope_for_evaluation(
                db, model, batch_bd, model_id=model_id, draft_preview=draft_preview,
                calendars=calendars,
            )
        except (GuidedDateScopeError, KPIUnsupportedCalendarError) as exc:
            return _KPICalendarRefused(str(exc)).window_response(kpi, batch_security_rules)
        if compiled_scope and isinstance(compiled_scope, dict):
            canonical = canonical_guided_period_formula(kpi.expression, batch_bd)
            compiled_scope = {**compiled_scope, **canonical}
            ctx.expression = canonical.get("expression", ctx.expression)
            batch_bd_where = compiled_scope.get("where_clause")
            fp = compiled_scope.get("filter_predicates", [])
            tp = compiled_scope.get("time_window_predicates") or []
            batch_bd_filter_where = " AND ".join(fp) if fp else None
            batch_bd_time_where = " AND ".join(tp) if tp else None
            batch_filter_predicate_list = fp if fp else None
            batch_formula_expression = compiled_scope.get("expression")
            batch_ti_type = compiled_scope.get("ti_type")
            batch_ti_grain = compiled_scope.get("ti_grain")
            batch_ti_n_periods = compiled_scope.get("ti_n_periods")
            batch_base_expression = compiled_scope.get("base_expression")
            batch_tw_start_sql = compiled_scope.get("time_window_start_sql")
            batch_tw_end_sql = compiled_scope.get("time_window_end_sql")
            batch_tw_end_inclusive = compiled_scope.get("time_window_end_inclusive", False)
            batch_share_type = compiled_scope.get("share_type")
            batch_share_dimension = compiled_scope.get("share_dimension")
            batch_share_n = compiled_scope.get("share_n")

    # Bug-5252: merge request-level filter predicates from the batch request
    # into the per-KPI business-definition filters so the evaluation SQL
    # includes them in its WHERE clause.
    if request_filter_predicates:
        all_fp = list(batch_filter_predicate_list or []) + request_filter_predicates
        batch_filter_predicate_list = all_fp
        batch_bd_filter_where = " AND ".join(all_fp)
        # Rebuild the combined where_clause (filters + time window)
        parts = [p for p in (batch_bd_filter_where, batch_bd_time_where) if p]
        batch_bd_where = " AND ".join(parts) if parts else batch_bd_where

    try:
        source_time = await _capture_kpi_scope_time(
            ctx.expression, batch_bd_where, model_id, model_slug, time_column, bearer,
            persona_id=persona_id, security_sink=batch_security_rules,
        )
        if source_time is not None:
            batch_bd_where = source_time.freeze(batch_bd_where)
            batch_bd_filter_where = source_time.freeze(batch_bd_filter_where)
            batch_bd_time_where = source_time.freeze(batch_bd_time_where)
            if batch_filter_predicate_list:
                batch_filter_predicate_list = [source_time.freeze(p) for p in batch_filter_predicate_list]
    except (ValueError, RequestError) as exc:
        if _is_model_not_deployed_error(exc):
            return _failed_evaluation(kpi.id, _MODEL_NOT_DEPLOYED_LABEL, batch_security_rules)
        detail = exc.label if isinstance(exc, _SourceQueryError) else "The source could not resolve the KPI reference time."
        return _failed_evaluation(kpi.id, detail, batch_security_rules)

    # Bug-8682: the provider was built by the CALLER, before the per-KPI scope
    # above existed, so its on-miss ``_get_measure_value`` fallback issued an
    # UNFILTERED ``SELECT SUM("X") FROM "<model>"`` — an EMEA KPI answered with
    # the all-regions number, at HTTP 200, in a cell that looks legitimate. All
    # five ``_evaluate_single_kpi`` call sites share this defect, so the slice is
    # bound HERE (the one place that knows it) rather than at each call site.
    provider.measure_where_clause = batch_bd_where

    if not kpi.expression and kpi.kpi_type != "composite":
        return KPIEvaluateResponse(kpi_id=kpi.id, status_label="No expression configured")

    # F-017-14: a measure-based target must be sliced the same way as the value
    # (EMEA target vs EMEA revenue), not against the unfiltered grand total.
    # Resolved AFTER the scope above so the slice includes the request-level
    # filters merged in by Bug-5252 — reading only ``_compiled.where_clause``
    # here compared an unfiltered target against a request-filtered value.
    if (
        kpi.target_type == "measure" and kpi.target_measure_id
        and not ctx.target_expression and ctx.target_value is None
    ):
        target_m = (
            next(
                (m for m in measure_map.values() if m.id == kpi.target_measure_id and m.model_id == model_id),
                None,
            )
            if measure_map is not None
            else await load_scoped_record(db, Measure, kpi.target_measure_id, model_id=model_id)
        )
        if target_m:
            # Bug-6663: catch query failures so a broken target query
            # surfaces as target_value=None (Evaluation failed label)
            # rather than an unhandled 500.
            try:
                ctx.target_value = await _get_measure_value(
                    model_id, target_m.name, bearer,
                    model_slug, default_aggregation(target_m),
                    persona_id=persona_id,
                    where_clause=batch_bd_where,
                    security_sink=batch_security_rules,
                )
            except Exception as exc:  # noqa: BLE001
                if _is_model_not_deployed_error(exc):
                    return KPIEvaluateResponse(
                        kpi_id=kpi.id,
                        value=None,
                        evaluation_failed=True,
                        status_label=_MODEL_NOT_DEPLOYED_LABEL,
                    )
                log.warning("Bug-6663: target measure query failed for KPI %s", kpi.id)
                ctx.target_value = None
                ctx.target_query_failed = True
                if isinstance(exc, _SourceQueryError):
                    target_failure_reason = exc.target_label

    # Try SQL compiler path first (matches single-evaluate endpoint pattern)
    if measure_map is not None:
        async def fallback_provider(expression: str) -> MeasureValueProvider:
            names = extract_measure_names(expression, include_time_intelligence=False)
            if not names:
                return provider
            # Bind the direct measure inputs for this leg together. Time
            # subtrees issue their own queries over their own period scopes.
            values = await _batch_get_measure_values(
                model_id, sorted(names), bearer, model_slug, measure_map,
                persona_id=persona_id, security_sink=batch_security_rules,
                where_clause=batch_bd_where,
            )
            scoped = _build_measure_provider(
                model_id, model_slug, bearer, measure_map, measure_value_cache=values,
                persona_id=persona_id, security_sink=batch_security_rules, where_clause=batch_bd_where,
            )
            return replace(provider, get_measure_value=scoped.get_measure_value)

        calendar_type, fiscal_year_start_month = calendars.get(str(dimension_id), (None, None))
        # Bug-8569: ONE evaluation context, shared by the value and target legs.
        # ``security_sink`` stays explicit at each call site (see the identical
        # note on the single-evaluate endpoint).
        value_leg_kwargs = dict(
            time_column=time_column,
            calendar_type=calendar_type,
            fiscal_year_start_month=fiscal_year_start_month,
            use_bound_calendar=use_bound_calendar,
            at_grain=kpi.at_grain,
            non_additive_agg=kpi.non_additive_agg,
            carry_forward=kpi.carry_forward,
            inner_agg=kpi.inner_agg,
            inner_grain=kpi.inner_grain,
            outer_agg=kpi.outer_agg,
            persona_id=persona_id,
            where_clause=batch_bd_where,
            filter_where_clause=batch_bd_filter_where,
            time_where_clause=batch_bd_time_where,
            guided_formula_expression=batch_formula_expression,
            ti_type=batch_ti_type,
            ti_grain=batch_ti_grain,
            ti_n_periods=batch_ti_n_periods,
            base_expression=batch_base_expression,
            time_window_start_sql=batch_tw_start_sql,
            time_window_end_sql=batch_tw_end_sql,
            time_window_end_inclusive=batch_tw_end_inclusive,
            share_type=batch_share_type,
            share_dimension=batch_share_dimension,
            share_n=batch_share_n,
            filter_predicate_list=batch_filter_predicate_list,
            source_time=source_time,
        )
        if kpi.kpi_type == "composite":
            # A composite's stored expression is a placeholder. Its value is
            # discarded and replaced by the weighted child score, so executing
            # it can only introduce a false governance verdict. Target queries
            # below remain authoritative and continue to populate this sink.
            value = None
        else:
            value = await _evaluate_expression_via_sql(
                ctx.expression, model_id, model_slug, bearer, measure_map, ctx,
                security_sink=batch_security_rules,
                **value_leg_kwargs,
            )
        if value is _TI_NO_TIME_DIMENSION:
            return KPIEvaluateResponse(
                kpi_id=kpi.id,
                value=None,
                evaluation_failed=True,
                status_label=_TI_NO_TIME_DIMENSION_LABEL,
            )
        if isinstance(value, (_SourceQueryError, _TIDecompositionFailed)):
            return _failed_evaluation(kpi.id, value.label, batch_security_rules)
        if value is _MODEL_NOT_DEPLOYED:
            return KPIEvaluateResponse(
                kpi_id=kpi.id,
                value=None,
                evaluation_failed=True,
                status_label=_MODEL_NOT_DEPLOYED_LABEL,
            )
        if _is_evaluation_failure(value):
            # A row-security denial restricts the parent composite as well.
            if row_security_denied_all(batch_security_rules):
                return KPIEvaluateResponse(
                    kpi_id=kpi.id,
                    value=None,
                    status_label=ROW_SECURITY_RESTRICTED_LABEL,
                    row_security_restricted=True,
                )
            return KPIEvaluateResponse(
                kpi_id=kpi.id,
                value=None,
                evaluation_failed=True,
                status_label="Evaluation failed — check KPI expression and model scope",
            )
        python_value = value is _COMPILER_UNSUPPORTED
        if python_value and time_column:
            # Python pipeline fallback resolves TI subtrees via the
            # decomposed machinery when a time dimension is bound.
            provider.evaluate_time_intelligence = _build_ti_evaluator(
                model_id, model_slug, bearer, measure_map,
                time_column=time_column,
                calc_agg_mode=ctx.calc_agg_mode,
                fiscal_year_start_month=fiscal_year_start_month,
                calendar_type=calendar_type if use_bound_calendar else None,
                filter_where_clause=batch_bd_filter_where,
                time_window_start_sql=batch_tw_start_sql,
                time_window_end_sql=batch_tw_end_sql,
                time_window_end_inclusive=batch_tw_end_inclusive,
                source_time=source_time,
                persona_id=persona_id,
                security_sink=batch_security_rules,
            )
        python_started_ns = None
        if python_value:
            python_started_ns = time.monotonic_ns()
            try:
                value_provider = await fallback_provider(ctx.expression)
                value = await _evaluate_python_expression(ctx.expression, ctx, value_provider)
            except _ModelNotDeployedError:
                return _failed_evaluation(kpi.id, _MODEL_NOT_DEPLOYED_LABEL, batch_security_rules)
            except (ValueError, RequestError) as exc:
                detail = "Query router unavailable" if isinstance(exc, RequestError) else str(exc)
                log.warning("KPI value measure query failed for %s: %s", kpi.id, detail)
                return _failed_evaluation(
                    kpi.id, _SOURCE_QUERY_FAILED_LABEL.format(detail=detail), batch_security_rules,
                )
            if isinstance(value, KPIEvaluateResponse):
                return _stamp_row_security_restriction(value, batch_security_rules)

        target: float | None = ctx.target_value
        # Bug-6251: resolve a prior_period target via its synthesized
        # prior_period(...) expression when no explicit target_expression was
        # stored, matching the single-evaluate path.
        target_expr = _kpi_target_expression(kpi)
        if target_failure_reason is not None:
            target = None
            ctx.target_query_failed = True
        elif target_expr:
            # Bug-8569: same context as the value leg, minus the value
            # expression's own decomposition/share metadata.
            t_val = await _evaluate_expression_via_sql(
                target_expr, model_id, model_slug, bearer,
                measure_map, ctx,
                security_sink=batch_security_rules,
                **_target_leg_kwargs(value_leg_kwargs),
            )
            if t_val is _COMPILER_UNSUPPORTED:
                provider.evaluate_time_intelligence = _build_ti_evaluator(
                    model_id, model_slug, bearer, measure_map,
                    time_column=time_column, calc_agg_mode=ctx.calc_agg_mode,
                    fiscal_year_start_month=fiscal_year_start_month,
                    calendar_type=calendar_type if use_bound_calendar else None,
                    filter_where_clause=batch_bd_filter_where,
                    time_window_start_sql=batch_tw_start_sql,
                    time_window_end_sql=batch_tw_end_sql,
                    time_window_end_inclusive=batch_tw_end_inclusive,
                    source_time=source_time,
                    persona_id=persona_id, security_sink=batch_security_rules,
                ) if time_column else None
                try:
                    target_provider = await fallback_provider(target_expr)
                    target = await _evaluate_python_target(target_expr, ctx, target_provider)
                except _ModelNotDeployedError:
                    return _failed_evaluation(kpi.id, _MODEL_NOT_DEPLOYED_LABEL, batch_security_rules)
                except (ValueError, RequestError) as exc:
                    log.warning("KPI target measure prefetch failed: %s", exc)
                    target_failure_reason = (
                        exc.target_label if isinstance(exc, _SourceQueryError) else _TARGET_QUERY_FAILED_LABEL
                    )
                    ctx.target_query_failed = True
                    target = None
                if isinstance(target, KPIEvaluateResponse):
                    target_failure_reason = _child_error_reason(target) or _TARGET_QUERY_FAILED_LABEL
                    ctx.target_query_failed = True
                    target = None
            elif t_val is _MODEL_NOT_DEPLOYED:
                return KPIEvaluateResponse(
                    kpi_id=kpi.id,
                    value=None,
                    evaluation_failed=True,
                    status_label=_MODEL_NOT_DEPLOYED_LABEL,
                )
            elif isinstance(t_val, _KPIPeriodRefused):
                return _failed_evaluation(kpi.id, t_val.target_label, batch_security_rules)
            elif isinstance(t_val, _SourceQueryError):
                target_failure_reason = t_val.target_label
                ctx.target_query_failed = True
                target = None
            elif t_val is _TI_NO_TIME_DIMENSION or _is_evaluation_failure(t_val):
                ctx.target_query_failed = True
                target = None
            else:
                target = t_val
        elif kpi.target_type == "static" and kpi.target_value is not None:
            target = Decimal(str(kpi.target_value))

        return _stamp_row_security_restriction(
            await _finalize_kpi_response(
                kpi, ctx, db, value, target,
                model_id=model_id, model_slug=model_slug, bearer=bearer,
                persona_id=persona_id, measure_map=measure_map,
                request_filtered=bool(request_filter_predicates),
                where_clause=batch_bd_where,
                filter_predicates=batch_filter_predicate_list,
                time_window_where=batch_bd_time_where,
                failure_reason=target_failure_reason,
                security_sink=batch_security_rules, value_leg=value_leg_kwargs,
                python_started_ns=python_started_ns,
            ),
            batch_security_rules,
        )

    # Fallback: Python evaluator
    try:
        response = await _evaluate_python_kpi_with_history(
            kpi, ctx, db, provider, model_id=model_id, persona_id=persona_id,
            request_filtered=bool(request_filter_predicates),
        )
    except _ModelNotDeployedError:
        return KPIEvaluateResponse(
            kpi_id=kpi.id,
            value=None,
            evaluation_failed=True,
            status_label=_MODEL_NOT_DEPLOYED_LABEL,
        )
    return _stamp_row_security_restriction(
        response, batch_security_rules,
    )


# ---------------------------------------------------------------------------
# Deploy / Undeploy (F-03)
# ---------------------------------------------------------------------------

@router.post(
    "/{kpi_id}/deploy",
    response_model=KPIResponse,
    dependencies=[require_role("modeler")],
)
async def deploy_kpi(
    model_id: UUID,
    kpi_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
) -> KPIResponse:
    """Mark a KPI as deployed (visible to JDBC/XMLA clients).

    F-017-01 (Opus R1): ``is_deployed`` is a publication flag layered on top of
    the deployed snapshot. Setting it on an UNDEPLOYED model has no serving
    effect (the snapshot authority withholds the KPI), but would leave an
    inconsistent governance state — refuse it so the modeller does not believe
    the KPI is live when it is not.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (read-modify-write: entity read UNDER lock)
        # Bug-7982: serialise KPI definition/governance writes against Save/revert.
        kpi = await load_scoped_record(db, KPI, kpi_id, model_id=model_id)
        if kpi is None:
            raise HTTPException(status_code=404, detail="KPI not found")

        # F-017-01: the model must be deployed before a KPI can be published.
        model = await db.get(Model, model_id)
        if model is None or getattr(model, "deployed_version_id", None) is None:
            raise HTTPException(
                status_code=409,
                detail="Cannot deploy a KPI on an undeployed model — deploy the model first",
            )

        if kpi.is_deployed:
            raise HTTPException(status_code=409, detail="KPI is already deployed")
        try:
            served = await resolve_served_kpi(db, model, kpi)
        except KpiSnapshotInvalidError as exc:
            raise HTTPException(
                status_code=409, detail=f"{KpiSnapshotInvalidError.error_code}: {exc}",
            ) from exc
        if not isinstance(served, ResolvedKpi):
            raise HTTPException(
                status_code=409,
                detail="Save and deploy the model with this KPI before publishing it",
            )
        # A composite is valued from its children, as evaluation does.
        if not served.kpi.expression and served.kpi.kpi_type != "composite":
            raise HTTPException(status_code=400, detail="Cannot deploy a KPI without an expression")

        deployed_at = await db.scalar(select(sa_func.clock_timestamp()))
        kpi.is_deployed = True
        kpi.deployed_at = deployed_at

        # F-017-12: audit BEFORE commit so the event shares the same
        # transaction as the flag change. Bug-9321: use audit_required
        # (fail-closed) so a persistence failure aborts the deploy rather
        # than silently dropping the governance evidence.
        await audit_required(
            db, action="kpi.deploy", severity="warn",
            actor_email=current_user.email,
            target_type="kpi", target_id=kpi.id,
            target_name=kpi.display_name or kpi.name,
            detail={"model_id": str(model_id)},
        )
        await db.commit()
        await db.refresh(kpi)

        await _invalidate_kpi_and_dependents(db, model_id, kpi_id, kpi.name)
        return _kpi_read_response(kpi)

    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post(
    "/{kpi_id}/undeploy",
    response_model=KPIResponse,
    dependencies=[require_role("modeler")],
)
async def undeploy_kpi(
    model_id: UUID,
    kpi_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
) -> KPIResponse:
    """Mark a KPI as undeployed (hidden from JDBC/XMLA clients)."""
    async for db in get_tenant_db(current_user.tenant_id):
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (read-modify-write: entity read UNDER lock)
        # Bug-7982: serialise KPI definition/governance writes against Save/revert.
        kpi = await load_scoped_record(db, KPI, kpi_id, model_id=model_id)
        if kpi is None:
            raise HTTPException(status_code=404, detail="KPI not found")
        if not kpi.is_deployed:
            raise HTTPException(status_code=409, detail="KPI is not deployed")

        kpi.is_deployed = False
        kpi.deployed_at = None

        # F-017-12: audit BEFORE commit (see deploy_kpi). Bug-9321: use
        # audit_required (fail-closed) so a persistence failure aborts the
        # undeploy rather than silently dropping the governance evidence.
        await audit_required(
            db, action="kpi.undeploy", severity="warn",
            actor_email=current_user.email,
            target_type="kpi", target_id=kpi.id,
            target_name=kpi.display_name or kpi.name,
            detail={"model_id": str(model_id)},
        )
        await db.commit()
        await db.refresh(kpi)

        await _invalidate_kpi_and_dependents(db, model_id, kpi_id, kpi.name)
        return _kpi_read_response(kpi)

    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---------------------------------------------------------------------------
# Snapshot endpoints (read-only)
# ---------------------------------------------------------------------------

async def _refuse_unproven_kpi_history_scope(
    db, *, model_id, current_user, persona_id, kpi,
):
    """Refuse model-wide history when live policy narrows the caller."""
    if not await _kpi_history_scope_is_full(
        db, model_id=model_id, current_user=current_user,
        persona_id=persona_id, kpi=kpi,
    ):
        raise HTTPException(
            status_code=409,
            detail="Historical KPI values are unavailable for narrowed access; use live evaluation",
        )


async def _kpi_history_scope_is_full(
    db, *, model_id, current_user, persona_id, kpi,
) -> bool:
    """One live admission rule for snapshots and inline history consumers."""
    if isinstance(current_user, CurrentServiceUser):
        return _kpi_history_service_authority.get()
    persona = await resolve_effective_persona(
        db, current_user=current_user, model_id=model_id,
        requested_persona_id=persona_id,
    )
    model = await db.get(Model, model_id)
    if model is None:
        raise HTTPException(status_code=404, detail="KPI not found")
    definitions, measures, _served = await _kpi_visibility_rows(db, model)
    served_kpi = definitions.get(kpi.id)
    has_cross_model_dependency = served_kpi is not None and _kpi_has_cross_model_dependency(
        served_kpi, definitions, measures,
    )
    has_default_filters = bool(getattr(persona, "default_filters", None))
    bypasses_rls = bool(getattr(persona, "bypass_row_security", False))
    if has_default_filters or has_cross_model_dependency:
        return False
    has_effective_rls = await _kpi_history_rls_narrows(
        db, model_id=model_id, current_user=current_user, bypasses_rls=bypasses_rls,
    )
    return not has_effective_rls


async def _kpi_history_available(
    db, *, model_id, persona_id, kpi, request_filtered: bool = False,
) -> bool:
    """Withhold stored history on any unproved live-evaluation scope."""
    if request_filtered or _kpi_transport_scope() or _kpi_session_vars.get():
        return False
    actor = _kpi_history_actor.get()
    if actor is None:
        return False
    key = (str(model_id), str(kpi.id), str(persona_id or ""))
    verdicts = _kpi_history_verdicts.get()
    if verdicts is not None and key in verdicts:
        return verdicts[key]
    try:
        allowed = await _kpi_history_scope_is_full(
            db, model_id=model_id, current_user=actor,
            persona_id=persona_id, kpi=kpi,
        )
    except Exception as exc:
        log.warning("KPI inline history scope unavailable for %s: %s", kpi.id, exc)
        allowed = False
    if verdicts is not None:
        verdicts[key] = allowed
    return allowed


async def _kpi_history_rls_narrows(
    db, *, model_id, current_user: CurrentUser, bypasses_rls: bool,
) -> bool:
    """Compile the effective principal policy; do not equate rule existence with restriction."""
    try:
        return await effective_row_security_narrows(
            db, model_id=model_id, current_user=current_user,
            bypasses_rls=bypasses_rls,
        )
    except Exception as exc:
        log.warning("KPI history RLS proof unavailable for model %s: %s", model_id, exc)
        raise HTTPException(
            status_code=503, detail="KPI history policy proof unavailable",
        ) from exc


@router.get(
    "/{kpi_id}/snapshots",
    response_model=list[KPISnapshotResponse],
    dependencies=[require_role("viewer", embed_capability="query")],
)
async def list_kpi_snapshots(
    project_id: UUID,
    model_id: UUID,
    kpi_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
    persona_id: UUID | None = Query(default=None),
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1)] = 100,
    query_scope: Annotated[None, Depends(_requested_kpi_scope)] = None,
) -> list[KPISnapshotResponse]:
    """Return historical snapshots for a KPI, newest first."""
    if limit > 1000:
        limit = 1000

    if _kpi_transport_scope():
        raise HTTPException(status_code=409, detail="Historical KPI snapshots have no requested-group execution proof; use live evaluation")

    async for db in get_tenant_db(current_user.tenant_id):
        kpi, _ = await _load_visible_kpi_or_404(
            db,
            project_id=project_id,
            model_id=model_id,
            kpi_id=kpi_id,
            current_user=current_user,
            persona_id=persona_id,
        )
        await _refuse_unproven_kpi_history_scope(
            db, model_id=model_id, current_user=current_user,
            persona_id=persona_id, kpi=kpi,
        )
        result = await db.execute(
            select(KPISnapshot)
            .where(KPISnapshot.kpi_id == kpi_id)
            .order_by(KPISnapshot.snapshot_at.desc())
            .offset(offset)
            .limit(limit)
        )
        rows = list(result.scalars().all())
        return [
            KPISnapshotResponse(
                id=s.id,
                kpi_id=s.kpi_id,
                snapshot_at=s.snapshot_at,
                value=float(s.value) if s.value is not None else None,
                target=float(s.target) if s.target is not None else None,
                status=s.status,
                status_label=s.status_label,
                trend_pct=float(s.trend_pct) if s.trend_pct is not None else None,
                filters_applied=s.filters_applied,
                evaluation_ms=s.evaluation_ms,
                created_at=s.created_at,
            )
            for s in rows
        ]

    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---------------------------------------------------------------------------
# Trend series (F-06)
# ---------------------------------------------------------------------------

@router.get(
    "/{kpi_id}/trend-series",
    response_model=list[KPITrendPoint],
    dependencies=[require_role("viewer", embed_capability="query")],
)
async def get_trend_series(
    project_id: UUID,
    model_id: UUID,
    kpi_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
    persona_id: UUID | None = Query(default=None),
    periods: Annotated[int, Query(ge=1)] = 12,
    query_scope: Annotated[None, Depends(_requested_kpi_scope)] = None,
) -> list[KPITrendPoint]:
    """Return sparkline data from historical snapshots.

    Returns up to ``periods`` most recent snapshots as trend points,
    oldest first (chronological order for charting).
    """
    if periods > 120:
        periods = 120

    if _kpi_transport_scope():
        raise HTTPException(status_code=409, detail="Historical KPI snapshots have no requested-group execution proof; use live evaluation")

    async for db in get_tenant_db(current_user.tenant_id):
        kpi, _ = await _load_visible_kpi_or_404(
            db,
            project_id=project_id,
            model_id=model_id,
            kpi_id=kpi_id,
            current_user=current_user,
            persona_id=persona_id,
        )
        await _refuse_unproven_kpi_history_scope(
            db, model_id=model_id, current_user=current_user,
            persona_id=persona_id, kpi=kpi,
        )
        result = await db.execute(
            select(KPISnapshot)
            .where(KPISnapshot.kpi_id == kpi_id)
            .order_by(KPISnapshot.snapshot_at.desc())
            .limit(periods)
        )
        rows = list(result.scalars().all())
        # Reverse to chronological order (oldest first)
        rows.reverse()
        return [
            KPITrendPoint(
                period=s.snapshot_at.isoformat(),
                value=float(s.value) if s.value is not None else None,
            )
            for s in rows
        ]

    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.get(
    "/{kpi_id}/snapshots/latest",
    response_model=KPISnapshotResponse | None,
    dependencies=[require_role("viewer", embed_capability="query")],
)
async def get_latest_kpi_snapshot(
    project_id: UUID,
    model_id: UUID,
    kpi_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
    persona_id: UUID | None = Query(default=None),
    query_scope: Annotated[None, Depends(_requested_kpi_scope)] = None,
) -> KPISnapshotResponse | None:
    """Return the most recent snapshot for a KPI, or null if none exist."""
    if _kpi_transport_scope():
        raise HTTPException(status_code=409, detail="Historical KPI snapshots have no requested-group execution proof; use live evaluation")

    async for db in get_tenant_db(current_user.tenant_id):
        kpi, _ = await _load_visible_kpi_or_404(
            db,
            project_id=project_id,
            model_id=model_id,
            kpi_id=kpi_id,
            current_user=current_user,
            persona_id=persona_id,
        )
        await _refuse_unproven_kpi_history_scope(
            db, model_id=model_id, current_user=current_user,
            persona_id=persona_id, kpi=kpi,
        )
        result = await db.execute(
            select(KPISnapshot)
            .where(KPISnapshot.kpi_id == kpi_id)
            .order_by(KPISnapshot.snapshot_at.desc())
            .limit(1)
        )
        s = result.scalars().first()
        if s is None:
            return None

        return KPISnapshotResponse(
            id=s.id,
            kpi_id=s.kpi_id,
            snapshot_at=s.snapshot_at,
            value=float(s.value) if s.value is not None else None,
            target=float(s.target) if s.target is not None else None,
            status=s.status,
            status_label=s.status_label,
            trend_pct=float(s.trend_pct) if s.trend_pct is not None else None,
            filters_applied=s.filters_applied,
            evaluation_ms=s.evaluation_ms,
            created_at=s.created_at,
        )

    raise HTTPException(status_code=500, detail="DB session exhausted")
