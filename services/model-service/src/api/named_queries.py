"""Named Query authoring API (model-service).

Mirrors ``src/api/pockets.py`` structure and RBAC: a Named Query is governed
modeler-authored model content (list/get viewer; create/patch/refresh/policy
modeler+; delete admin). The definition is MODEL-BOUND semantic SQL over the
model's logical surface (never raw dialect SQL); it is re-validated against the
CURRENT deployed model at create/update (via the query-router /validate
endpoint) and at every refresh (drift check).

The materialisation runs on the shared artifact substrate
(``shared/named_query/refresh.py``) — full CTAS in v1; incremental is deferred.
"""
from __future__ import annotations

from typing import Annotated
from shared.auth.project_access import load_scoped_record
from shared.db.transaction_release import release_task_sessions
from src.api._field_surface import draft_catalogue_requested, parse_model_choices, requested_query_scope
from src.api._saved_item_visibility import LibraryScope, RequestedLibraryScope

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from sqlalchemy import case, func as sa_func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.config.bootstrap import system_snapshot_get
from shared.config.resolver import get_setting
from shared.config.settings import get_settings
from shared.db.models import (
    Model,
    ModelParameter,
    NamedQuery,
    NamedQueryArtifact,
    NamedQueryRefreshPolicy,
    NamedQueryRefreshRun,
    NamedSet,
    QueryLog,
)
from shared.db.session import get_system_db, get_tenant_db
from shared.fingerprint_saving import CACHE_HIT_STATUS
from shared.named_object_names import reference_spellings
from shared.schemas.pydantic_models import (
    NamedQueryCreate,
    NamedQueryResponse,
    NamedQueryUpdate,
    NamedQueryValidateRequest,
    NamedQueryValidateResponse,
    NamedQueryRefreshPolicyResponse,
    NamedQueryRefreshPolicyUpsert,
    NamedQueryRefreshRunResponse,
    NamedQueryAnalyticsResponse,
    NamedQueryFallbackReasonCount,
)
from src.api._model_lock import acquire_model_definition_lock
from src.api._scope import ensure_model_in_project
from src.api._validator_unavailable import router_refusal_text, validator_unavailable
from src.api.versions import _evict_query_router_cache
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role, role_can_author
from src.deployed_metadata import deployed_family
from src.named_query_validation import (
    NamedQueryValidationError,
    check_column_cap,
    derive_definition_metadata,
)

logger = logging.getLogger(__name__)
_settings = get_settings()

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/named-queries",
    tags=["named-queries"],
)


class RouterUnavailableError(RuntimeError):
    """The query-router validator could not answer (network / 5xx)."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _run_named_query_refresh_in_background(
    tenant_id: str,
    named_query_id: UUID,
    run_id: UUID,
    bearer_token: str | None,
) -> None:
    """Execute a queued Named Query refresh off the request path.

    Mirrors ``pockets._run_pocket_refresh_in_background``: opens its own
    tenant-scoped session and adopts the pre-created ``queued`` run row.
    Never raises out; a crash leaves the run failed, never stuck in queued.
    """
    from shared.named_query.refresh import refresh_named_query_artifact, stamp_named_query_refresh_failure

    try:
        async for db in get_tenant_db(tenant_id):
            try:
                await refresh_named_query_artifact(
                    named_query_id,
                    db,
                    triggered_by="api",
                    bearer_token=bearer_token,
                    tenant_id=tenant_id,
                    existing_run_id=run_id,
                )
            except Exception as exc:
                logger.exception(
                    "Async named-query refresh crashed for named_query=%s "
                    "run=%s: %s",
                    named_query_id, run_id, exc,
                )
                try:
                    # The refresh may have left this session in PostgreSQL's
                    # aborted-transaction state. Roll back before any read,
                    # including the queued run lookup; otherwise the fallback
                    # can never stamp the failure (Bug-9193).
                    await db.rollback()
                    run = await load_scoped_record(db, NamedQueryRefreshRun, run_id, named_query_id=named_query_id)
                    if run is not None and run.status in ("queued", "running"):
                        # Bug-9193: this is the background refresh funnel's
                        # last shared write site.  A crash can happen outside
                        # ``refresh_named_query_artifact`` (session setup,
                        # wrapper code, or a future refresh entry-point
                        # change), so the fallback failure mutation must use
                        # the same per-model definition lock as the normal
                        # refresh path.
                        nq = await db.get(NamedQuery, named_query_id)
                        if nq is None:
                            return
                        await acquire_model_definition_lock(db, nq.model_id)
                        await db.refresh(run)
                        if run.status not in ("queued", "running"):
                            return
                        artifact = await _get_artifact(db, named_query_id)
                        stamp_named_query_refresh_failure(artifact, run, str(exc))
                        await db.commit()
                except Exception:
                    logger.exception(
                        "Failed to mark named-query run %s failed", run_id
                    )
    except Exception:
        logger.exception(
            "Async named-query refresh session setup failed for run=%s", run_id
        )


# Bug-8870: the cloned ``_get_scoped_model`` replaced with
# ``_scope.ensure_model_in_project``. Thin positional wrapper kept to avoid
# rewriting every call site in one lane.


async def _get_artifact(
    db, named_query_id: UUID
) -> Optional[NamedQueryArtifact]:
    result = await db.execute(
        select(NamedQueryArtifact).where(
            NamedQueryArtifact.named_query_id == named_query_id
        )
    )
    return result.scalar_one_or_none()


async def _validate_via_router(
    model_id: UUID,
    sql: str,
    bearer: str,
    timeout_s: float = 30.0,
    query_scope: dict | None = None,
    persona_id: str | None = None,
) -> dict:
    """POST the SQL to the query-router's /validate endpoint.

    Same verdict split as pockets: a 4xx is a verdict on the SQL (ValueError);
    a network error or 5xx is a RouterUnavailableError -> 503, never 400.
    """
    url = f"{_settings.QUERY_ROUTER_URL}/api/v1/validate"
    # Bug-13236: the router waits on the source; end this task's read-only
    # metadata transactions first so they hold no locks meanwhile.
    await release_task_sessions()
    headers = {"Authorization": f"Bearer {bearer}"}
    body = {
        "model_id": str(model_id),
        "raw_query": sql,
        "protocol": "jdbc",
        "dialect": "postgres",
    }
    body.update({k: v for k, v in (query_scope or {}).items() if not k.startswith("_") and v})
    if persona_id:
        body["persona_id"] = persona_id
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.post(url, json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise RouterUnavailableError(f"{type(exc).__name__}: {exc}") from exc
    if resp.status_code >= 500:
        raise RouterUnavailableError(f"router returned HTTP {resp.status_code}")
    if resp.status_code >= 400:
        detail = router_refusal_text(resp)
        raise ValueError(detail)
    return resp.json()


def _router_unavailable_http(exc: Exception) -> HTTPException:
    return validator_unavailable("named query", exc)


async def _effective_column_cap(
    db, model_id: UUID, per_nq_cap: Optional[int]
) -> int:
    if per_nq_cap is not None:
        return int(per_nq_cap)
    return int(system_snapshot_get("named_query.max_columns"))


async def _check_at_namespace_collision(
    db,
    model_id: UUID,
    name: str,
    *,
    exclude_named_query_id: Optional[UUID] = None,
) -> None:
    """Reject if the canonical name collides across the shared @ namespace.

    Named Query names share the ``@`` namespace with model parameters and
    named sets (case-insensitive, Bug-7663 precedent). A collision at query
    time would be ambiguous — a hard 400/409, never a silent winner.
    """
    spellings = reference_spellings(name)
    param_row = (
        await db.execute(
            select(ModelParameter.id, ModelParameter.name).where(
                ModelParameter.model_id == model_id,
                sa_func.lower(ModelParameter.name).in_(spellings),
            ).limit(1)
        )
    ).first()
    if param_row is not None:
        _, param_name = param_row
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"A model parameter called '{param_name}' already exists in "
                f"this model. Named Queries, named lists and parameters share "
                f"the @ namespace and must have unique names "
                f"(case-insensitive)."
            ),
        )
    ns_row = (
        await db.execute(
            select(NamedSet.id, NamedSet.name).where(
                NamedSet.model_id == model_id,
                sa_func.lower(NamedSet.name).in_(spellings),
            ).limit(1)
        )
    ).first()
    if ns_row is not None:
        _, ns_name = ns_row
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"A named set called '{ns_name}' already exists in this "
                f"model. Named Queries, named lists and parameters share the "
                f"@ namespace and must have unique names (case-insensitive)."
            ),
        )
    nq_stmt = select(NamedQuery.id, NamedQuery.name).where(
        NamedQuery.model_id == model_id,
        sa_func.lower(NamedQuery.name).in_(spellings),
    )
    if exclude_named_query_id is not None:
        nq_stmt = nq_stmt.where(NamedQuery.id != exclude_named_query_id)
    nq_row = (await db.execute(nq_stmt.limit(1))).first()
    if nq_row is not None:
        _, nq_name = nq_row
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"A Named Query called '{nq_name}' already exists in this "
                f"model (names are case-insensitive)."
            ),
        )


def _to_response(nq: NamedQuery) -> NamedQueryResponse:
    """Build the response including nested artifact + policy, loaded eagerly
    by the callers via selectinload."""
    return NamedQueryResponse(
        id=nq.id,
        model_id=nq.model_id,
        name=nq.name,
        display_name=nq.display_name,
        description=nq.description,
        display_folder=nq.display_folder,
        definition_sql=nq.definition_sql,
        output_columns=nq.output_columns,
        shape=nq.shape,
        row_cap=nq.row_cap,
        column_cap=nq.column_cap,
        certification_status=nq.certification_status,
        created_by=nq.created_by,
        artifact=(
            {
                "id": nq.artifact.id,
                "target_id": nq.artifact.target_id,
                "physical_table_name": nq.artifact.physical_table_name,
                "target_schema": nq.artifact.target_schema,
                "row_count": nq.artifact.row_count,
                "status": nq.artifact.status,
                "failure_reason": nq.artifact.failure_reason,
                "last_refresh_at": nq.artifact.last_refresh_at,
                "retired_at": nq.artifact.retired_at,
            }
            if nq.artifact is not None
            else None
        ),
        refresh_policy=(
            {
                "cron_expression": nq.refresh_policy_row.cron_expression,
                "is_enabled": nq.refresh_policy_row.is_enabled,
            }
            if nq.refresh_policy_row is not None
            else None
        ),
        created_at=nq.created_at,
        updated_at=nq.updated_at,
    )


def _load_options():
    return (
        selectinload(NamedQuery.artifact),
        selectinload(NamedQuery.refresh_policy_row),
    )


def _authoring_requested(
    current_user: CurrentUser, role: str | None, scope: RequestedLibraryScope, version_id: UUID | None,
) -> bool:
    return role_can_author(role) and draft_catalogue_requested(
        current_user, persona_id=scope.persona_id, query_scope=None,
        deployed_only=bool(version_id or scope.fact_group_id or scope.model_persona or scope.model_fact_group),
    )


async def _published_named_query_responses(
    db, model: Model, current_user: CurrentUser, scope: RequestedLibraryScope,
    expected_deployed_version_id: UUID | None,
) -> list[NamedQueryResponse]:
    """Read the router's catalogue under the caller's own authorization."""
    version_id = model.deployed_version_id
    if expected_deployed_version_id is not None and expected_deployed_version_id != version_id:
        raise HTTPException(status_code=409, detail="Deployed model changed; reload named objects")
    if version_id is None:
        return []
    params: dict[str, str | list[str]] = {
        "expected_deployed_version_id": str(version_id), "include_named_sets": "false",
    }
    if scope.persona_id:
        params["persona_id"] = str(scope.persona_id)
    if scope.fact_group_id:
        params["fact_group_id"] = str(scope.fact_group_id)
    for key, values in (("model_persona", scope.model_persona), ("model_fact_group", scope.model_fact_group)):
        if values:
            params[key] = [f"{operand}:{choice}" for operand, choice in parse_model_choices(values).items()]
    model_id = model.id
    family = await deployed_family(
        db, model_id=model_id, family="named_queries", expected_version_id=str(version_id),
    )
    await release_task_sessions()
    timeout = system_snapshot_get("metadata.field_surface_timeout_seconds")
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(
                f"{_settings.QUERY_ROUTER_URL}/api/v1/models/{model_id}/named-objects",
                params=params,
                headers={"Authorization": f"Bearer {current_user.raw_token}"},
            )
        if response.status_code in (400, 403, 404, 409, 422):
            raise HTTPException(status_code=response.status_code, detail=router_refusal_text(response))
        response.raise_for_status()
        catalogue = response.json()
        if catalogue["model_id"] != str(model_id) or catalogue["deployed_version_id"] != str(version_id):
            raise HTTPException(status_code=409, detail="Deployed model changed; reload named objects")
        responses = []
        for row in catalogue["named_queries"]:
            if not row["sql_usable"]:
                continue
            published = family.rows[row["id"]]
            columns = row["output_columns"]
            responses.append(NamedQueryResponse(
                id=row["id"], model_id=model_id, name=row["name"],
                display_name=published.get("display_name"), description=row.get("description"),
                display_folder=row.get("display_folder"),
                definition_sql="",
                certification_status=published.get("certification_status", "draft"),
                output_columns=columns if all(column.get("type") for column in columns) else None,
                shape=row["shape"], created_at=family.published_at, updated_at=family.published_at,
            ))
        return responses
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise _router_unavailable_http(exc) from exc


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------

@router.get("", response_model=list[NamedQueryResponse])
async def list_named_queries(
    project_id: UUID,
    model_id: UUID,
    scope: LibraryScope,
    expected_deployed_version_id: UUID | None = None,
    current_user: CurrentUser = Depends(forbid_embed_user),
    role: str | None = require_role("viewer"),
) -> list[NamedQueryResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        if not _authoring_requested(current_user, role, scope, expected_deployed_version_id):
            return await _published_named_query_responses(
                db, model, current_user, scope, expected_deployed_version_id,
            )
        result = await db.execute(
            select(NamedQuery)
            .where(NamedQuery.model_id == model_id)
            .options(*_load_options())
            .order_by(NamedQuery.created_at, NamedQuery.id)
        )
        return [_to_response(nq) for nq in result.scalars().all()]


@router.get("/{named_query_id}", response_model=NamedQueryResponse)
async def get_named_query(
    project_id: UUID,
    model_id: UUID,
    named_query_id: UUID,
    scope: LibraryScope,
    expected_deployed_version_id: UUID | None = None,
    current_user: CurrentUser = Depends(forbid_embed_user),
    role: str | None = require_role("viewer"),
) -> NamedQueryResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        if not _authoring_requested(current_user, role, scope, expected_deployed_version_id):
            for published in await _published_named_query_responses(
                db, model, current_user, scope, expected_deployed_version_id,
            ):
                if published.id == named_query_id:
                    return published
            raise HTTPException(status_code=404, detail="Named Query not found")
        result = await db.execute(
            select(NamedQuery)
            .where(NamedQuery.id == named_query_id, NamedQuery.model_id == model_id)
            .options(*_load_options())
        )
        nq = result.scalar_one_or_none()
        if nq is None:
            raise HTTPException(status_code=404, detail="Named Query not found")
        return _to_response(nq)


@router.get(
    "/{named_query_id}/analytics",
    response_model=NamedQueryAnalyticsResponse,
)
async def named_query_analytics(
    project_id: UUID,
    model_id: UUID,
    named_query_id: UUID,
    days: int = Query(30, ge=1, le=365),
    sys_db: AsyncSession = Depends(get_system_db),
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> NamedQueryAnalyticsResponse:
    """Return existing QueryLog cost telemetry attributed to one Named Query.

    The model and Named Query are resolved inside the current tenant session
    before any log aggregation. This preserves the same project/model/NQ
    authority as the authoring and health routes and prevents a guessed UUID
    from becoming a cross-project or cross-tenant analytics oracle.
    """
    since = datetime.now(timezone.utc) - timedelta(days=days)
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        nq_result = await db.execute(
            select(NamedQuery.id).where(
                NamedQuery.id == named_query_id,
                NamedQuery.model_id == model_id,
            )
        )
        if nq_result.scalar_one_or_none() is None:
            raise HTTPException(status_code=404, detail="Named Query not found")

        base_filters = (
            QueryLog.model_id == model_id,
            QueryLog.named_query_id == named_query_id,
            QueryLog.created_at >= since,
        )
        fallback = QueryLog.named_query_fallback_reason.is_not(None)
        fallback_success = fallback & (QueryLog.status == "success")
        fallback_cost_sample = fallback_success & (
            QueryLog.cache_status.is_distinct_from(CACHE_HIT_STATUS)
        )
        materialized_success = (~fallback) & (QueryLog.status == "success")
        summary_result = await db.execute(
            select(
                sa_func.count().label("total_queries"),
                sa_func.sum(case((fallback, 1), else_=0)).label("fallback_queries"),
                sa_func.sum(
                    case((materialized_success, 1), else_=0)
                ).label("materialized_queries"),
                sa_func.sum(
                    case((fallback & (QueryLog.status == "error"), 1), else_=0)
                ).label("fallback_failures"),
                sa_func.avg(
                    case((fallback_cost_sample, QueryLog.execution_ms), else_=None)
                ).label("avg_fallback_execution_ms"),
                sa_func.avg(
                    case((fallback_cost_sample, QueryLog.bytes_processed), else_=None)
                ).label("avg_fallback_bytes_processed"),
            ).where(*base_filters)
        )
        summary = summary_result.one()
        total_queries = int(summary.total_queries or 0)
        fallback_queries = int(summary.fallback_queries or 0)
        materialized_queries = int(summary.materialized_queries or 0)
        fallback_failures = int(summary.fallback_failures or 0)
        avg_execution_ms = (
            float(summary.avg_fallback_execution_ms)
            if summary.avg_fallback_execution_ms is not None
            else None
        )
        avg_bytes = (
            float(summary.avg_fallback_bytes_processed)
            if summary.avg_fallback_bytes_processed is not None
            else None
        )

        reason_result = await db.execute(
            select(
                QueryLog.named_query_fallback_reason.label("reason"),
                sa_func.count().label("count"),
            )
            .where(*base_filters, fallback)
            .group_by(QueryLog.named_query_fallback_reason)
            .order_by(sa_func.count().desc(), QueryLog.named_query_fallback_reason)
        )
        reasons = [
            NamedQueryFallbackReasonCount(reason=row.reason, count=int(row.count))
            for row in reason_result.all()
            if row.reason
        ]

        expensive_fallback = (
            avg_execution_ms is not None and avg_execution_ms > 0
        ) or (avg_bytes is not None and avg_bytes > 0)
        sustained_fallback_count = int(
            await get_setting(
                "named_query.analytics_sustained_fallback_count",
                system_session=sys_db,
                tenant_session=db,
                model_id=model_id,
            )
        )
        sustained = fallback_queries >= sustained_fallback_count
        recommendation = (
            "repair_named_query_materialisation"
            if sustained and expensive_fallback
            else "none"
        )
        recommendation_reason = (
            "sustained_expensive_fallback"
            if recommendation != "none"
            else None
        )
        return NamedQueryAnalyticsResponse(
            named_query_id=named_query_id,
            window_days=days,
            total_queries=total_queries,
            materialized_queries=materialized_queries,
            fallback_queries=fallback_queries,
            fallback_failures=fallback_failures,
            fallback_rate=(fallback_queries / total_queries * 100)
            if total_queries
            else 0.0,
            avg_fallback_execution_ms=(
                round(avg_execution_ms, 1) if avg_execution_ms is not None else None
            ),
            avg_fallback_bytes_processed=(
                round(avg_bytes, 1) if avg_bytes is not None else None
            ),
            fallback_reasons=reasons,
            recommendation=recommendation,
            recommendation_reason=recommendation_reason,
        )
    # ``get_tenant_db`` always yields once for a valid tenant; this keeps the
    # return contract explicit for type-checkers and unusual test doubles.
    return NamedQueryAnalyticsResponse(
        named_query_id=named_query_id,
        window_days=days,
        total_queries=0,
        materialized_queries=0,
        fallback_queries=0,
        fallback_failures=0,
        fallback_rate=0.0,
    )


@router.post(
    "/validate",
    response_model=NamedQueryValidateResponse,
    dependencies=[require_role("modeler")],
)
async def validate_named_query_sql(
    project_id: UUID,
    model_id: UUID,
    body: NamedQueryValidateRequest,
    persona_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(forbid_embed_user),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> NamedQueryValidateResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        return await _run_definition_validation(
            model_id, body.definition_sql, current_user.raw_token,
            query_scope=query_scope,
            persona_id=query_scope["_field_surface"]["persona_id"] if query_scope else str(persona_id) if persona_id else None,
        )


async def _run_definition_validation(
    model_id: UUID,
    definition_sql: str,
    bearer: str,
    *,
    column_cap: Optional[int] = None,
    query_scope: dict | None = None,
    persona_id: str | None = None,
) -> NamedQueryValidateResponse:
    """Shared create/update/validate core: router bind + metadata derive."""
    try:
        validation = await _validate_via_router(model_id, definition_sql, bearer,
            **({"query_scope": query_scope, "persona_id": persona_id} if query_scope or persona_id else {}))
    except RouterUnavailableError as exc:
        raise _router_unavailable_http(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not validation.get("ok"):
        return NamedQueryValidateResponse(
            is_valid=False, errors=validation.get("errors", [])
        )
    # The router bound these fields on the caller's requested model surface.
    # A second metadata read could observe a different definition or persona.
    dimension_types = {
        name.lower(): data_type
        for name, data_type in (validation.get("dimension_types") or {}).items()
    }
    measure_names = {name.lower() for name in (validation.get("requested_measures") or [])}
    try:
        derived = derive_definition_metadata(
            definition_sql,
            dimension_types=dimension_types,
            measure_names=measure_names,
        )
    except NamedQueryValidationError as exc:
        return NamedQueryValidateResponse(is_valid=False, errors=[str(exc)])
    if column_cap is not None:
        try:
            check_column_cap(
                derived["output_columns"], effective_column_cap=column_cap
            )
        except NamedQueryValidationError as exc:
            return NamedQueryValidateResponse(is_valid=False, errors=[str(exc)])
    return NamedQueryValidateResponse(
        is_valid=True,
        output_columns=derived["output_columns"],
        shape=derived["shape"],
    )


@router.post(
    "",
    response_model=NamedQueryResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_named_query(
    project_id: UUID,
    model_id: UUID,
    body: NamedQueryCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> NamedQueryResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-7982: serialise definition writes against Save/revert.
        await acquire_model_definition_lock(db, model_id)

        await _check_at_namespace_collision(db, model_id, body.name)

        effective_col_cap = await _effective_column_cap(
            db, model_id, body.column_cap
        )
        validation = await _run_definition_validation(
            model_id,
            body.definition_sql,
            current_user.raw_token,
            column_cap=effective_col_cap,
        )
        if not validation.is_valid:
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "Named Query SQL failed validation.",
                    "errors": validation.errors,
                },
            )

        nq = NamedQuery(
            model_id=model_id,
            name=body.name,
            display_name=body.display_name,
            description=body.description,
            display_folder=body.display_folder,
            definition_sql=body.definition_sql,
            output_columns=[
                {"name": c.name, "type": c.type}
                for c in validation.output_columns
            ],
            shape=validation.shape or "projection",
            row_cap=body.row_cap,
            column_cap=body.column_cap,
            certification_status=body.certification_status,
            created_by=current_user.email,
        )
        db.add(nq)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "A Named Query with this name already exists for this "
                    "model (names are case-insensitive)."
                ),
            )

        if body.refresh_policy == "schedule":
            db.add(NamedQueryRefreshPolicy(
                named_query_id=nq.id,
                cron_expression=body.refresh_cron,
                is_enabled=(
                    body.refresh_policy_enabled
                    if body.refresh_policy_enabled is not None
                    else True
                ),
            ))
        await db.commit()
        await db.refresh(nq)
        result = await db.execute(
            select(NamedQuery).where(NamedQuery.id == nq.id).options(*_load_options())
        )
        return _to_response(result.scalar_one())


@router.patch(
    "/{named_query_id}",
    response_model=NamedQueryResponse,
    dependencies=[require_role("modeler")],
)
async def update_named_query(
    project_id: UUID,
    model_id: UUID,
    named_query_id: UUID,
    body: NamedQueryUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> NamedQueryResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Read the definition only after any publication rewrite has committed.
        await acquire_model_definition_lock(db, model_id)
        result = await db.execute(
            select(NamedQuery)
            .where(NamedQuery.id == named_query_id, NamedQuery.model_id == model_id)
            .options(*_load_options())
        )
        nq = result.scalar_one_or_none()
        if nq is None:
            raise HTTPException(status_code=404, detail="Named Query not found")
        if body.name is not None:
            await _check_at_namespace_collision(
                db, model_id, body.name, exclude_named_query_id=nq.id
            )
            nq.name = body.name

        new_definition = body.definition_sql
        if new_definition is not None or "column_cap" in body.model_fields_set:
            effective_col_cap = await _effective_column_cap(
                db,
                model_id,
                body.column_cap if "column_cap" in body.model_fields_set else nq.column_cap,
            )
            validation = await _run_definition_validation(
                model_id,
                new_definition if new_definition is not None else nq.definition_sql,
                current_user.raw_token,
                column_cap=effective_col_cap,
            )
            if not validation.is_valid:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "message": "Named Query SQL failed validation.",
                        "errors": validation.errors,
                    },
                )
            if new_definition is not None:
                nq.definition_sql = new_definition
                nq.output_columns = [
                    {"name": c.name, "type": c.type}
                    for c in validation.output_columns
                ]
                nq.shape = validation.shape or "projection"

        for field in (
            "display_name", "description", "display_folder",
            "certification_status",
        ):
            value = getattr(body, field)
            if value is not None:
                setattr(nq, field, value)
        if "row_cap" in body.model_fields_set:
            nq.row_cap = body.row_cap
        if "column_cap" in body.model_fields_set:
            nq.column_cap = body.column_cap

        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "A Named Query with this name already exists for this "
                    "model (names are case-insensitive)."
                ),
            )
        await db.refresh(nq)
        result = await db.execute(
            select(NamedQuery).where(NamedQuery.id == nq.id).options(*_load_options())
        )
        return _to_response(result.scalar_one())


@router.delete(
    "/{named_query_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("admin")],
)
async def delete_named_query(
    project_id: UUID,
    model_id: UUID,
    named_query_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        result = await db.execute(
            select(NamedQuery)
            .where(NamedQuery.id == named_query_id, NamedQuery.model_id == model_id)
            .options(*_load_options())
        )
        nq = result.scalar_one_or_none()
        if nq is None:
            raise HTTPException(status_code=404, detail="Named Query not found")
        # Bug-7982: serialise definition writes against Save/revert.
        await acquire_model_definition_lock(db, model_id)

        from shared.physical_cleanup import (
            attempt_scheduled_physical_cleanup,
            schedule_model_physical_cleanup,
        )

        # Bug-11489: physical DDL cannot roll back with metadata. Capture the
        # existing cleanup owner's identity in this transaction; drain only
        # after the Named Query deletion has committed.
        await schedule_model_physical_cleanup(
            db,
            model_id=model_id,
            aggregate_definitions=(),
            pocket_definitions=(),
            named_query_artifacts=(nq.artifact,) if nq.artifact is not None else (),
            requested_by="named_query_delete",
        )

        await db.delete(nq)
        await db.commit()
        await attempt_scheduled_physical_cleanup(db)
        await _evict_query_router_cache(model_id, current_user.tenant_id)
        return None


# ---------------------------------------------------------------------------
# Refresh
# ---------------------------------------------------------------------------

@router.post(
    "/{named_query_id}/refresh",
    response_model=NamedQueryRefreshRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[require_role("modeler")],
)
async def refresh_named_query(
    project_id: UUID,
    model_id: UUID,
    named_query_id: UUID,
    background_tasks: BackgroundTasks,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> NamedQueryRefreshRunResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        nq = await load_scoped_record(db, NamedQuery, named_query_id, model_id=model_id)
        if nq is None:
            raise HTTPException(status_code=404, detail="Named Query not found")
        # Bug-7982: serialise the queued run write against Save/revert (the
        # heavy materialisation runs on the background task's own session).
        await acquire_model_definition_lock(db, model_id)

        run = NamedQueryRefreshRun(
            named_query_id=named_query_id,
            refresh_mode="full",
            status="queued",
            triggered_by="api",
        )
        db.add(run)
        await db.commit()
        await db.refresh(run)
        run_id = run.id

        background_tasks.add_task(
            _run_named_query_refresh_in_background,
            current_user.tenant_id,
            named_query_id,
            run_id,
            current_user.raw_token or None,
        )
        return NamedQueryRefreshRunResponse.model_validate(run)


@router.get(
    "/{named_query_id}/refresh/runs",
    response_model=list[NamedQueryRefreshRunResponse],
)
async def list_named_query_runs(
    project_id: UUID,
    model_id: UUID,
    named_query_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> list[NamedQueryRefreshRunResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        nq = await load_scoped_record(db, NamedQuery, named_query_id, model_id=model_id)
        if nq is None:
            raise HTTPException(status_code=404, detail="Named Query not found")
        result = await db.execute(
            select(NamedQueryRefreshRun)
            .where(NamedQueryRefreshRun.named_query_id == named_query_id)
            .order_by(NamedQueryRefreshRun.started_at.desc())
            .limit(100)
        )
        return [
            NamedQueryRefreshRunResponse.model_validate(r)
            for r in result.scalars().all()
        ]


@router.get(
    "/{named_query_id}/refresh/policy",
    response_model=NamedQueryRefreshPolicyResponse,
)
async def get_named_query_refresh_policy(
    project_id: UUID,
    model_id: UUID,
    named_query_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> NamedQueryRefreshPolicyResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        nq = await load_scoped_record(db, NamedQuery, named_query_id, model_id=model_id)
        if nq is None:
            raise HTTPException(status_code=404, detail="Named Query not found")
        result = await db.execute(
            select(NamedQueryRefreshPolicy).where(
                NamedQueryRefreshPolicy.named_query_id == named_query_id
            )
        )
        policy = result.scalar_one_or_none()
        return NamedQueryRefreshPolicyResponse(
            cron_expression=policy.cron_expression if policy else None,
            is_enabled=policy.is_enabled if policy else False,
        )


@router.put(
    "/{named_query_id}/refresh/policy",
    response_model=NamedQueryRefreshPolicyResponse,
    dependencies=[require_role("modeler")],
)
async def upsert_named_query_refresh_policy(
    project_id: UUID,
    model_id: UUID,
    named_query_id: UUID,
    body: NamedQueryRefreshPolicyUpsert,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> NamedQueryRefreshPolicyResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        nq = await load_scoped_record(db, NamedQuery, named_query_id, model_id=model_id)
        if nq is None:
            raise HTTPException(status_code=404, detail="Named Query not found")
        # Bug-7982: the policy row is snapshot-owned (serialised + rehydrated).
        await acquire_model_definition_lock(db, model_id)

        result = await db.execute(
            select(NamedQueryRefreshPolicy).where(
                NamedQueryRefreshPolicy.named_query_id == named_query_id
            )
        )
        policy = result.scalar_one_or_none()
        if policy is None:
            policy = NamedQueryRefreshPolicy(named_query_id=named_query_id)
            db.add(policy)
        if body.cron_expression is not None:
            policy.cron_expression = body.cron_expression
        if body.is_enabled is not None:
            policy.is_enabled = body.is_enabled
        await db.commit()
        await db.refresh(policy)
        return NamedQueryRefreshPolicyResponse(
            cron_expression=policy.cron_expression,
            is_enabled=policy.is_enabled,
        )
