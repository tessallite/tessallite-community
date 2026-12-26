"""Pocket table CRUD + refresh routes."""
from __future__ import annotations

import logging
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import UUID

import httpx
import sqlglot
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import case, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from shared.auth.project_access import load_scoped_record
from shared.config.bootstrap import system_snapshot_get
from shared.artifact_table_name import new_artifact_table_name
from shared.audit.logger import audit_required
from shared.pocket.budget import (
    PocketBudgetUsageUnknownError, current_pocket_usage,
    require_measured_usage, resolve_effective_budget,
)
from shared.config.settings import get_settings
# Bug-8453: the single definition of the /execute row-security contract.
from shared.security.execute_contract import (
    RowSecurityDeniedError,
    execute_response_denied_all,
)
from shared.db.models import (
    DataTarget,
    FactGroup,
    Model,
    LocalUser,
    PocketDefinition,
    PocketPredicate,
    PocketRefreshPolicy,
    PocketRefreshRun,
    ProjectConnection,
    QueryLog,
    RouteLog,
)
from shared.schemas.connection_type import normalize_connection_type
from shared.fingerprint_saving import CACHE_HIT_STATUS, WindowSavings, combine_savings, display_savings_by_artifact
from shared.hit_rate import query_statistics_filters
from shared.db.session import get_tenant_db
# Bug-8581: the ONE cache-eviction helper. It mints a short-lived internal
# tenant-admin service token carrying only SCOPE_CACHE_EVICT — forwarding the
# caller's bearer would silently 403 for a project-scoped modeler (Bug-6204),
# which is how an eviction call can appear wired and do nothing. Imported rather
# than re-implemented so a pocket delete cannot drift from what deploy does.
from shared.db.transaction_release import release_task_sessions
from src.api.versions import _evict_query_router_cache
from shared.aggregate_connection import is_same_database, resolve_source_connection
from shared.pocket.fingerprint import predicate_set_hash
from shared.pocket.predicate_data import predicate_value_json, predicate_values
from shared.pocket.capacity import PocketCapacityError, reserve_pocket_capacity
from shared.pocket.refresh import (
    RouterUnavailableError,
    _mint_service_token as _mint_pocket_refresh_token,
    router_validation_body,
    unsupported_pocket_combo_reason,
    drop_pocket_storage,
    refresh_pocket_definition,
    stamp_pocket_refresh_failure,
)
from shared.security.predicate_compiler import (
    POCKET_IDP_SUBJECT_ERROR_CODE, POCKET_IDP_SUBJECT_REASON,
    pocket_creator_requires_idp_subject,
)
from shared.pocket_refresh_lock import (
    PocketRefreshInFlightError,
    pocket_refresh_lock,
)
from shared.source_executor import resolve_connector_type
from shared.connector_qualify import is_date_anchor_type, quote_identifier
from shared.pocket.structure import collect_pocket_structure_violations
from shared.schemas.pydantic_models import (
    PocketDefinitionCreate,
    PocketDefinitionResponse,
    PocketDefinitionUpdate,
    PocketCompoundEdit,
    PocketDryRunRequest,
    PocketDryRunResponse,
    PocketRefreshPolicyResponse,
    PocketRefreshPolicyUpsert,
    PocketRefreshRunResponse,
    PocketValidateRequest,
    PocketValidateResponse,
    PocketViolationItem,
)
from src.api._validator_unavailable import router_refusal_text, validator_unavailable
from src.api import _persona_scope
from src.api._model_lock import acquire_model_definition_lock
from src.api._pocket_size import measure_pocket_rows, refuse_pocket_over_row_limit
from src.api._scope import ensure_model_in_project, ensure_ref_in_model
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role

logger = logging.getLogger(__name__)
_settings = get_settings()

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/pockets",
    tags=["pockets"],
)


async def _run_pocket_refresh_in_background(
    tenant_id: str,
    pocket_id: UUID,
    run_id: UUID,
    bearer_token: str | None,
    *,
    model_id: UUID | None = None,
) -> None:
    """F-005-23: execute a queued pocket refresh off the request path.

    Opens its own tenant-scoped DB session (the request session is closed by
    the time this runs) and adopts the pre-created ``queued`` run row via
    ``existing_run_id`` so the same run transitions queued → running →
    completed/failed. Never raises — ``refresh_pocket_definition`` records its
    own failure on the run row; this wrapper only guards against an unexpected
    crash leaving the run stuck in ``queued``.
    """
    try:
        async for db in get_tenant_db(tenant_id):
            try:
                await refresh_pocket_definition(
                    pocket_id,
                    db,
                    triggered_by="api",
                    refresh_mode="manual",
                    bearer_token=bearer_token,
                    tenant_id=tenant_id,
                    existing_run_id=run_id,
                )
            except Exception as exc:
                logger.exception(
                    "Async pocket refresh crashed for pocket=%s run=%s: %s",
                    pocket_id, run_id, exc,
                )
                # Best-effort: mark the run failed so it does not hang in queued.
                try:
                    await db.rollback()
                    run = await load_scoped_record(
                        db, PocketRefreshRun, run_id, pocket_definition_id=pocket_id
                    )
                    if model_id is not None:
                        pocket = await load_scoped_record(
                            db, PocketDefinition, pocket_id, model_id=model_id
                        )
                    else:
                        pocket = await db.get(PocketDefinition, pocket_id)
                    if pocket is None or run is None:
                        return
                    await acquire_model_definition_lock(db, pocket.model_id)
                    await db.refresh(run)
                    await db.refresh(pocket)
                    if run.status in ("queued", "running"):
                        stamp_pocket_refresh_failure(pocket, run, str(exc))
                        await db.commit()
                except Exception:
                    logger.exception("Failed to mark pocket run %s failed", run_id)
    except Exception:
        logger.exception("Async pocket refresh session setup failed for run=%s", run_id)


# Bug-8870: the cloned ``_get_scoped_model`` replaced with
# ``_scope.ensure_model_in_project``. Thin positional wrapper kept to avoid
# rewriting every call site in one lane.


async def _resolve_effective_pocket_budget(db, model: Model) -> int | None:
    """Bug-7005 / Bug-8112: the owner is ``shared.pocket.budget``."""
    return await resolve_effective_budget(model, db)


async def _current_pocket_usage_bytes(db, model_id: UUID) -> int | None:
    """Bug-7005 / Bug-8112: the owner is ``shared.pocket.budget``."""
    return await current_pocket_usage(model_id, db)


def _router_unavailable_http(exc: Exception) -> HTTPException:
    """Bug-8162: the 503 a router outage surfaces as (never a 400/422)."""
    return validator_unavailable("pocket", exc)


async def _validate_incremental_column(
    model: Model, name: str | None, bearer: str, *, fact_group_id: UUID | None = None,
) -> None:
    """Use the existing model bind to type the watermark's output name."""
    if name is None:
        return
    try:
        validation = await _validate_via_router(
            model.id,
            f"SELECT {quote_identifier('postgresql', name)} "
            f"FROM {quote_identifier('postgresql', model.slug)}",
            bearer,
            **({"fact_group_id": fact_group_id} if fact_group_id is not None else {}),
        )
    except RouterUnavailableError as exc:
        raise _router_unavailable_http(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid incremental_column: {exc}") from exc
    dimensions = validation.get("requested_dimensions") or []
    if not validation.get("ok") or len(dimensions) != 1:
        raise HTTPException(
            status_code=422,
            detail="incremental_column must name one date or timestamp column of this model.",
        )
    types = validation.get("dimension_types")
    if not isinstance(types, dict) or not types.get(dimensions[0]):
        raise _router_unavailable_http(RouterUnavailableError("router omitted bound dimension types"))
    if not is_date_anchor_type(types[dimensions[0]]):
        raise HTTPException(
            status_code=422,
            detail="incremental_column must name one date or timestamp column of this model.",
        )


async def _validate_via_router(
    model_id: UUID,
    sql: str,
    bearer: str,
    timeout_s: float = 30.0,
    *, fact_group_id: UUID | None = None,
) -> dict:
    """POST the SQL to the query-router's /validate endpoint.

    Raises ``ValueError`` when the router returns a client-level (4xx)
    rejection — a verdict on the SQL — and ``RouterUnavailableError`` when it
    could not answer at all (network error, or a 5xx from the router/proxy).
    Bug-8162: before that split, a 5xx surfaced to the user as "Pocket SQL
    failed validation" (blaming correct SQL for the router being down) and a
    network error escaped uncaught as a 500.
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
        "client_kind": "maintenance",
    }
    if fact_group_id is not None:
        body["fact_group_id"] = str(fact_group_id)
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
    # Bug-11753: a 200 whose body is not JSON (a proxy page) carries no
    # verdict; a bare ValueError here would read as "invalid SQL" upstream.
    try:
        data = resp.json()
    except ValueError as exc:
        raise RouterUnavailableError(f"router returned a non-JSON body: {exc}") from exc
    # Bug-11570: the shared body check refuses a router that omits ``limit``.
    return router_validation_body(data)


def _predicates_from_validation(validation: dict) -> list[dict]:
    """Build the authoritative PocketPredicate rows from the validated SQL.

    Bug-1093 / Bug-1096 (F-005): the `PocketPredicate` child rows MUST describe
    the cached slice exactly, because the query-router's matcher trusts them to
    decide routability. The only trustworthy description of the cached rows is
    the WHERE-clause the engine actually executed, so predicates are derived
    authoritatively from the router-extracted `filters` (the same sqlglot-based
    extraction the validator already ran). Any client-supplied `predicates`
    payload is ignored — it can under-describe the SQL and make a narrowed
    pocket over-claim coverage. The extraction is never branched on database
    type; it reuses the validation response verbatim.

    Bug-6989: deduplicate by (column_name, operator, value_json) before
    returning. A query with redundant predicates (``WHERE x = 1 AND x = 1``)
    produces duplicate filter entries; inserting those as PocketPredicate rows
    violates the UNIQUE constraint and surfaces a misleading 409 "already
    exists" error instead of succeeding.
    """
    normalised: list[dict] = []
    seen: set[tuple] = set()
    for f in (validation.get("filters") or []):
        column_name = str(f.get("dimension_name") or "").strip()
        operator = str(f.get("operator") or "eq").strip().lower()
        if not column_name:
            continue
        values = predicate_values(f)
        # A list needs a tuple before it can participate in the dedup key.
        dedup_key = (column_name, operator, _hashable_value(values["value"]), values.get("like_escape"))
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        normalised.append({"column_name": column_name, "operator": operator, **values})
    return normalised


def _hashable_value(val: object) -> object:
    """Convert a predicate value to a hashable form for deduplication."""
    if isinstance(val, list):
        return tuple(val)
    if isinstance(val, dict):
        return tuple(sorted(val.items()))
    return val


def _check_pocket_structure(
    validation: dict,
    model_slug: str,
) -> list[PocketViolationItem]:
    """Check pocket-specific structural rules from router /validate response.

    F-005-03: delegates to the single shared grammar
    (``shared.pocket.structure.collect_pocket_structure_violations``) so the
    model-service API, the optimizer auto-create path, and the scheduled-refresh
    path all enforce the identical model-subset contract. These are simple
    field checks — no SQL parsing.
    """
    return [
        PocketViolationItem(
            code=v.code,
            message=v.message,
            suggestion=v.suggestion,
        )
        for v in collect_pocket_structure_violations(validation, model_slug)
    ]


class PocketMetricsResponse(BaseModel):
    total_pockets: int
    fresh_pockets: int
    stale_pockets: int
    invalidating_pockets: int
    failed_pockets: int
    ineligible_pockets: int
    retired_pockets: int
    pocket_hit_rate: float
    pocket_time_saved_ms: int | None
    pocket_time_savings: WindowSavings
    pocket_storage_bytes: int | None
    pocket_evictions_24h: int
    top_pockets: list[dict]
    # F-005-22: live signal when a pocket is fresh (materialised) yet has never
    # matched a query since its last refresh — a sign its predicate shape does
    # not line up with real traffic. ``zero_match_fresh_pockets`` counts those
    # pockets; ``top_skip_reason``/``top_skip_count`` surface the single most
    # common reason the router skipped a pocket route for this model in the
    # recent window, so a modeler can see *why* (e.g. ``no_tenant_filter``)
    # rather than guessing.
    zero_match_fresh_pockets: int = 0
    top_skip_reason: str | None = None
    top_skip_count: int = 0


@router.get("", response_model=list[PocketDefinitionResponse])
async def list_pockets(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> list[PocketDefinitionResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        result = await db.execute(
            select(PocketDefinition)
            .where(
                PocketDefinition.model_id == model_id,
                PocketDefinition.retired_at.is_(None),
            )
            .options(
                selectinload(PocketDefinition.predicates),
                selectinload(PocketDefinition.refresh_policy_row),
            )
            .order_by(PocketDefinition.created_at.desc())
        )
        return [PocketDefinitionResponse.model_validate(p) for p in result.scalars().all()]


@router.get("/metrics", response_model=PocketMetricsResponse)
async def pocket_metrics(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> PocketMetricsResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)

        result = await db.execute(
            select(PocketDefinition)
            .where(PocketDefinition.model_id == model_id)
            .order_by(PocketDefinition.hit_count.desc(), PocketDefinition.last_access_at.desc().nullslast())
        )
        pockets = list(result.scalars().all())
        active = [p for p in pockets if p.retired_at is None]
        total = len(active)
        # Population eligibility is proven per query by the router and is not
        # a property of a pocket; only the lifecycle status is counted here.
        ineligible = sum(1 for p in active if p.status == "ineligible")
        fresh = sum(1 for p in active if p.status == "fresh")
        stale = sum(1 for p in active if p.status == "stale")
        invalidating = sum(1 for p in active if p.status == "invalidating")
        failed = sum(1 for p in active if p.status == "failed")
        state_total = fresh + stale + invalidating + failed + ineligible
        if state_total != total:
            # A new/unknown lifecycle token must not be silently omitted from
            # the product metrics. Fail loudly until its producer/consumer
            # contract is updated.
            raise RuntimeError(
                "Pocket metrics status counters do not reconcile with total "
                f"({state_total} != {total})"
            )
        retired = sum(1 for p in pockets if p.retired_at is not None)
        storage = await current_pocket_usage(model_id, db)
        now = datetime.now(timezone.utc)
        day_ago = now - timedelta(hours=24)
        time = await display_savings_by_artifact(db, model_id, day_ago, now, route="pocket")
        savings = combine_savings(time.values())
        evictions_24h = sum(
            1
            for p in pockets
            if p.retired_at is not None
            and (p.retired_at if p.retired_at.tzinfo else p.retired_at.replace(tzinfo=timezone.utc)) >= day_ago
        )
        # F-005-08 (Bug-2251): hit RATIO = pocket-routed queries / all queries
        # for this model (the business question the design doc promises),
        # computed from QueryLog route_type proportions — NOT total hits / pocket
        # count (which could exceed 1.0 and answered no real question).
        route = case(
            (QueryLog.cache_status == CACHE_HIT_STATUS, "cache"), else_=QueryLog.route_type,
        )
        route_counts = await db.execute(
            select(route, func.count())
            .where(
                QueryLog.model_id == model_id, QueryLog.status == "success",
                QueryLog.created_at >= day_ago, QueryLog.created_at <= now,
                *query_statistics_filters(QueryLog),
            )
            .group_by(route)
        )
        counts = {rt: int(c) for rt, c in route_counts.all()}
        total_queries = sum(counts.values())
        pocket_queries = counts.get("pocket", 0)
        hit_rate = (pocket_queries / total_queries) if total_queries else 0.0

        # F-005-22: a fresh pocket that has not matched a query since its last
        # refresh is silently providing zero value. "matched since refresh" is
        # true when last_match_at is set and is at or after last_refresh_at.
        def _matched_since_refresh(p: PocketDefinition) -> bool:
            if p.last_match_at is None:
                return False
            if p.last_refresh_at is None:
                return True
            lm = p.last_match_at if p.last_match_at.tzinfo else p.last_match_at.replace(tzinfo=timezone.utc)
            lr = p.last_refresh_at if p.last_refresh_at.tzinfo else p.last_refresh_at.replace(tzinfo=timezone.utc)
            return lm >= lr

        zero_match_fresh = sum(
            1
            for p in active
            if p.status == "fresh"
            and not _matched_since_refresh(p)
        )

        # F-005-22: surface the single most common reason the router skipped a
        # pocket route for this model over the recent window, read from the
        # already-persisted RouteLog.detail JSON ('pocket_skipped_reason'). This
        # reuses existing telemetry — the matcher is untouched.
        top_skip_reason: str | None = None
        top_skip_count = 0
        if zero_match_fresh:
            skip_window = datetime.now(timezone.utc) - timedelta(days=7)
            skip_expr = RouteLog.detail["pocket_skipped_reason"].astext
            skip_rows = await db.execute(
                select(skip_expr, func.count())
                .join(QueryLog, QueryLog.id == RouteLog.query_log_id)
                .where(
                    QueryLog.model_id == model_id,
                    RouteLog.created_at >= skip_window,
                    skip_expr.is_not(None),
                )
                .group_by(skip_expr)
                .order_by(func.count().desc())
                .limit(1)
            )
            top = skip_rows.first()
            if top is not None and top[0]:
                top_skip_reason = str(top[0])
                top_skip_count = int(top[1])

        top_pockets = [
            {
                "pocket_id": str(p.id),
                "physical_table_name": p.physical_table_name,
                "status": p.status,
                "hit_count": int(p.hit_count or 0),
                "ttl_days": int(p.ttl_days or 0),
                "matched_since_refresh": _matched_since_refresh(p),
            }
            for p in active[:10]
        ]
        return PocketMetricsResponse(
            total_pockets=total,
            fresh_pockets=fresh,
            stale_pockets=stale,
            invalidating_pockets=invalidating,
            failed_pockets=failed,
            ineligible_pockets=ineligible,
            retired_pockets=retired,
            pocket_hit_rate=round(hit_rate, 4),
            pocket_time_saved_ms=round(savings.measured.amount) if savings.measured else None,
            pocket_time_savings=savings,
            pocket_storage_bytes=storage,
            pocket_evictions_24h=evictions_24h,
            top_pockets=top_pockets,
            zero_match_fresh_pockets=zero_match_fresh,
            top_skip_reason=top_skip_reason,
            top_skip_count=top_skip_count,
        )


@router.get("/{pocket_id}", response_model=PocketDefinitionResponse)
async def get_pocket(
    project_id: UUID,
    model_id: UUID,
    pocket_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> PocketDefinitionResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        result = await db.execute(
            select(PocketDefinition)
            .where(PocketDefinition.id == pocket_id, PocketDefinition.model_id == model_id)
            .options(
                selectinload(PocketDefinition.predicates),
                selectinload(PocketDefinition.refresh_policy_row),
            )
        )
        pocket = result.scalar_one_or_none()
        if pocket is None:
            raise HTTPException(status_code=404, detail="Pocket not found")
        return PocketDefinitionResponse.model_validate(pocket)


async def _pocket_combo_error(
    db, model_id: UUID, target: DataTarget, *, project_id: UUID
) -> str | None:
    """Return an error string if `target`'s connector cannot pair with the
    model's source connector for pocket materialisation, else None.

    Bug-5898: shared by create/update and by validate/dry-run so "validated"
    always means "this target combination can actually be created and
    refreshed" — see unsupported_pocket_combo_reason for the authoritative
    rule (mirrored from shared/pocket/refresh.py).
    """
    target_conn_id = getattr(target, "project_connection_id", None)
    target_conn = (
        await load_scoped_record(
            db, ProjectConnection, target_conn_id, project_id=project_id
        )
        if target_conn_id
        else None
    )
    if target_conn is None:
        return "Pocket target connection is unavailable."
    target_connector = normalize_connection_type((target_conn.connection_type or "").lower())
    source_conn = await resolve_source_connection(model_id, db)
    source_connector = await resolve_connector_type(source_conn)
    cross_db = not is_same_database(source_conn, target_conn)
    return unsupported_pocket_combo_reason(source_connector, target_connector, cross_db)


async def resolve_pocket_creator_id(db, current_user: CurrentUser) -> UUID:
    """Pin the authenticated tenant account, not an editable email string."""
    creator = (
        await db.execute(select(LocalUser).where(
            func.lower(LocalUser.email) == current_user.email.strip().lower(),
            LocalUser.is_active.is_(True),
        ))
    ).scalar_one_or_none()
    if creator is None:
        raise HTTPException(status_code=403, detail="Pocket creator account is unavailable or disabled")
    return creator.id


async def _refuse_idp_dependent_creator(db, model_id: UUID, current_user: CurrentUser) -> None:
    """A saved pocket must be refreshable without the creator's live IdP token."""
    persona = await _persona_scope.resolve_effective_persona(
        db, current_user=current_user, model_id=model_id,
        requested_persona_id=None,
    )
    if await pocket_creator_requires_idp_subject(db, model_id, persona):
        raise HTTPException(
            status_code=422,
            detail={
                "code": POCKET_IDP_SUBJECT_ERROR_CODE,
                "message": POCKET_IDP_SUBJECT_REASON,
            },
        )


async def _audit_pocket(
    db, current_user: CurrentUser, action: str, pocket: PocketDefinition,
    project_id: UUID, model_id: UUID, **detail,
) -> None:
    """Record a pocket change in the same transaction as the change."""
    await audit_required(
        db, action=action, severity="warn" if action == "pocket.delete" else "info",
        actor_email=current_user.email, target_type="pocket",
        target_id=pocket.id, target_name=pocket.physical_table_name,
        detail={"project_id": str(project_id), "model_id": str(model_id), **detail},
    )


@router.post(
    "",
    response_model=PocketDefinitionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_pocket(
    project_id: UUID,
    model_id: UUID,
    body: PocketDefinitionCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PocketDefinitionResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        creator_id = await resolve_pocket_creator_id(db, current_user)
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await _refuse_idp_dependent_creator(db, model_id, current_user)
        if body.fact_group_id is not None:
            await ensure_ref_in_model(db, FactGroup, ref_id=body.fact_group_id,
                model_id=model_id, project_id=project_id, field_name="fact_group_id")
        group_context = {"fact_group_id": body.fact_group_id} if body.fact_group_id is not None else {}

        try:
            validation = await _validate_via_router(
                model_id, body.defining_sql, current_user.raw_token, **group_context
            )
        except RouterUnavailableError as exc:
            # Bug-8162: unreachable validator — refuse, but as 503 ("unknown,
            # retry"), never 400 ("your SQL is wrong").
            raise _router_unavailable_http(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        if not validation.get("ok"):
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "Pocket SQL failed validation.",
                    "errors": validation.get("errors", []),
                },
            )

        slug = (getattr(model, "slug", "") or "").lower()
        violations = _check_pocket_structure(validation, slug)
        if violations:
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "Pocket SQL is not a valid model subset.",
                    "violations": [v.model_dump() for v in violations],
                },
            )

        target = await load_scoped_record(db, DataTarget, body.target_id, model_id=model_id)
        if target is None:
            raise HTTPException(status_code=400, detail="Invalid target_id for model")

        # Bug-5200 / Bug-5475: reject an unsupported source/target connector
        # combination at creation rather than letting the pocket persist and
        # fail (or hang) on every refresh. Pocket materialisation supports a
        # postgresql/redshift/bigquery target, but only same-connector
        # combinations: a BigQuery target requires a BigQuery source (atomic
        # CREATE OR REPLACE), and cross-database streaming is PG-family only.
        # The authoritative validation lives in shared/pocket/refresh.py
        # (unsupported_pocket_combo_reason); this is the create-time mirror.
        combo_error = await _pocket_combo_error(
            db, model_id, target, project_id=project_id
        )
        if combo_error is not None:
            raise HTTPException(status_code=400, detail=combo_error)

        await refuse_pocket_over_row_limit(
            db, model_id, body.defining_sql, tenant_id=current_user.tenant_id, **group_context,
        )

        # Bug-7005: enforce the effective pocket size budget on manual/UI create.
        # The optimizer auto-create path
        # (services/optimizer/src/lifecycle/pocket_creator.py) refuses a new
        # pocket once the model's resolved budget is exhausted, but manual creation
        # bypassed it entirely — a modeler could add pockets past the configured
        # cap. A manual pocket is not materialised at create time (status="stale",
        # storage_bytes NULL), so we cannot size the new slice here; the faithful
        # mirror of the optimizer's "budget exhausted" guard is to refuse a new
        # pocket when live usage already meets or exceeds the budget. The refresh
        # path (shared/pocket/refresh.py) remains the post-materialisation check.
        budget = await _resolve_effective_pocket_budget(db, model)
        if budget is not None:
            try:
                used = require_measured_usage(await _current_pocket_usage_bytes(db, model_id))
            except PocketBudgetUsageUnknownError as exc:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
            if used >= budget:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Pocket storage budget exhausted "
                        f"({used} of {budget} bytes used); retire a pocket or "
                        f"raise the budget before creating another."
                    ),
                )

        allowed = system_snapshot_get("pocket.allowed_refresh_policies")
        if body.refresh_policy not in set(allowed or []):
            raise HTTPException(
                status_code=400,
                detail=f"refresh_policy must be one of {allowed}",
            )

        # Bug-6993: PocketDefinitionCreate.ttl_days now carries a schema-level
        # gt=0 constraint, so a non-positive value 422s before this handler
        # ever runs — the previous "silently substitute the tenant's
        # pocket.ttl_days config default for a caller-supplied 0" fallback is
        # unreachable and has been removed rather than left as dead code.
        ttl_days = int(body.ttl_days)

        physical_table_name = new_artifact_table_name("pocket", model.seed)

        # Bug-1096 (F-005): derive the predicate rows authoritatively from the
        # validated SQL's extracted filters. Client-supplied `body.predicates`
        # are ignored — trusting them lets a caller persist a predicate set that
        # under-describes (over-claims coverage of) the cached rows, which the
        # matcher would then route incomplete results to with no error.
        normalised_predicates = _predicates_from_validation(validation)

        # F-005-19 (Bug-2260): an empty query_fingerprint makes every such
        # pocket collide on the (model_id, fingerprint, predicate_set_hash)
        # identity index. The router always returns a fingerprint for a valid
        # parse; an empty one means the validation contract was not met, so fail
        # loud rather than persist a degenerate identity.
        fingerprint = (validation.get("query_fingerprint") or "").strip()
        if not fingerprint:
            raise HTTPException(
                status_code=400,
                detail="Pocket SQL produced no query fingerprint; cannot establish a stable pocket identity.",
            )
        await _validate_incremental_column(model, body.incremental_column, current_user.raw_token, **group_context)
        try:
            await reserve_pocket_capacity(db, model_id)
        except PocketCapacityError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        pocket = PocketDefinition(
            model_id=model_id,
            created_by=creator_id,
            fact_group_id=body.fact_group_id,
            creation_origin="manual",
            target_id=body.target_id,
            physical_table_name=physical_table_name,
            defining_sql=body.defining_sql,
            query_fingerprint=fingerprint,
            predicate_set_hash=predicate_set_hash(normalised_predicates),
            refresh_policy=body.refresh_policy,
            refresh_cron=body.refresh_cron,
            incremental_column=body.incremental_column,
            incremental_lookback_hours=body.incremental_lookback_hours,
            ttl_days=ttl_days,
            status="stale",
        )
        db.add(pocket)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A pocket with the same query shape and predicate set already exists for this model.",
            )

        for pred in normalised_predicates:
            db.add(PocketPredicate(
                pocket_definition_id=pocket.id,
                column_name=pred["column_name"],
                operator=pred["operator"],
                value_json=predicate_value_json(pred),
            ))

        # Bug-5199 / Bug-7007: when the create payload requests a scheduled
        # refresh, create the PocketRefreshPolicy child row IN THE SAME
        # transaction so the scheduler's refresh_due_pockets query (which
        # filters on enabled PocketRefreshPolicy rows with a cron) picks it up.
        # Bug-7007: the complete initial policy travels in the create payload so
        # this is the ONLY transaction — the caller no longer needs a second
        # PUT .../refresh/policy request to finish configuring the pocket (which
        # could fail and leave the pocket persisted with a mismatched policy).
        # ``refresh_policy_enabled`` defaults to enabled for a scheduled pocket
        # when the caller omits it (the prior always-enabled behaviour).
        if body.refresh_policy == "schedule" and body.refresh_cron:
            policy_enabled = (
                body.refresh_policy_enabled
                if body.refresh_policy_enabled is not None
                else True
            )
            db.add(PocketRefreshPolicy(
                pocket_definition_id=pocket.id,
                cron_expression=body.refresh_cron,
                is_enabled=policy_enabled,
            ))

        await _audit_pocket(db, current_user, "pocket.create", pocket, project_id, model_id)
        await db.commit()

        result = await db.execute(
            select(PocketDefinition)
            .where(PocketDefinition.id == pocket.id, PocketDefinition.model_id == model_id)
            .options(
                selectinload(PocketDefinition.predicates),
                selectinload(PocketDefinition.refresh_policy_row),
            )
        )
        persisted = result.scalar_one()
        return PocketDefinitionResponse.model_validate(persisted)


# Cron fields cannot contain whitespace-free garbage; the structural fallback
# accepts only cron-legal characters (digits, ``* / , -`` and month/day names).
_CRON_FIELD_RE = re.compile(r"[0-9*/,\-A-Za-z]+")


def _validate_pocket_cron(value: str) -> str:
    """Bug-6108: reject an unparseable ``refresh_cron`` so a PATCH cannot write a
    schedule the sweep can never fire.

    Bug-6593: this is now defense-in-depth. The authoritative gate is the
    ``PocketDefinitionUpdate`` schema validator (``_check_refresh_cron``), which
    rejects an unparseable cron at the request-body boundary with a Pydantic 422
    — the same status ``PocketDefinitionCreate`` returns for the same malformed
    input, keeping create and update consistent. By the time this handler runs
    the cron has already passed that check, so this call only ever sees a valid,
    trimmed value; it stays as a guard for any internal caller that constructs
    ``updates`` without going through the schema.

    Uses ``croniter`` for exact validation when it is importable, and falls back
    to a structural 5/6-field check otherwise. ``croniter`` is a transitive dep
    of the shared package (pythonpath-wired, not pip-installed into the
    model-service image), so it may be absent at runtime — the import must never
    hard-fail the request (the scheduler's is_due check is the ultimate safety
    net for a subtly-invalid cron; this guard catches obvious garbage).
    """
    cron = value.strip()
    try:
        from croniter import croniter  # type: ignore

        ok = bool(croniter.is_valid(cron))
    except ImportError:
        parts = cron.split()
        ok = len(parts) in (5, 6) and all(
            _CRON_FIELD_RE.fullmatch(p) for p in parts
        )
    if not ok:
        raise HTTPException(
            status_code=400, detail=f"Invalid cron expression: {value!r}"
        )
    return cron


async def _prepare_pocket_definition_update(
    db,
    *,
    model: Model,
    pocket: PocketDefinition,
    body: PocketDefinitionUpdate,
    current_user: CurrentUser,
) -> tuple[dict, list[dict] | None]:
    """Validate a definition edit using the canonical PATCH contract.

    Compound history edits and ordinary PATCHes must have identical semantic
    gates before either one mutates a pocket.  Keeping this preparation phase
    side-effect free also lets the compound route validate its child policy in
    the same transaction without a weaker parallel SQL validator.
    """
    updates = body.model_dump(exclude_unset=True)
    updates["creation_origin"] = "manual"
    rebuilt_predicates: list[dict] | None = None
    group_id = updates.get("fact_group_id", getattr(pocket, "fact_group_id", None))
    if group_id is not None:
        await ensure_ref_in_model(db, FactGroup, ref_id=group_id,
            model_id=model.id, project_id=model.project_id, field_name="fact_group_id")
    group_context = {"fact_group_id": group_id} if group_id is not None else {}

    definition_changed = any(key in updates for key in (
        "defining_sql", "fact_group_id", "incremental_column", "incremental_lookback_hours",
    ))
    # The writer remains subject to the route's modeller authorization. The
    # saved definition must also bind under the identity the next refresh uses.
    creator_bearer = (
        _mint_pocket_refresh_token(current_user.tenant_id, pocket.created_by)
        if definition_changed else None
    )

    if "refresh_policy" in updates and updates["refresh_policy"] is not None:
        allowed = system_snapshot_get("pocket.allowed_refresh_policies")
        if updates["refresh_policy"] not in set(allowed or []):
            raise HTTPException(
                status_code=400,
                detail=f"refresh_policy must be one of {allowed}",
            )
    if "refresh_cron" in updates and updates["refresh_cron"]:
        updates["refresh_cron"] = _validate_pocket_cron(updates["refresh_cron"])

    if definition_changed:
        defining_sql = updates.get("defining_sql", pocket.defining_sql)
        try:
            validation = await _validate_via_router(
                model.id, defining_sql, creator_bearer, **group_context
            )
        except RouterUnavailableError as exc:
            raise _router_unavailable_http(exc) from exc
        except ValueError as exc:
            if str(exc) == POCKET_IDP_SUBJECT_REASON:
                raise HTTPException(status_code=422, detail={
                    "code": POCKET_IDP_SUBJECT_ERROR_CODE,
                    "message": POCKET_IDP_SUBJECT_REASON,
                }) from exc
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        if not validation.get("ok"):
            raise HTTPException(
                status_code=422,
                detail={
                    "message": "Pocket SQL failed validation.",
                    "errors": validation.get("errors", []),
                },
            )
        slug = (getattr(model, "slug", "") or "").lower()
        violations = _check_pocket_structure(validation, slug)
        if violations:
            raise HTTPException(
                status_code=422,
                detail={
                    "message": "Pocket SQL is not a valid model subset.",
                    "violations": [v.model_dump() for v in violations],
                },
            )
        # Every definition edit re-binds the effective watermark under the
        # creator: a SQL-only or lookback-only edit must not keep a column the
        # creator can no longer read.
        await _validate_incremental_column(model,
            updates.get("incremental_column", getattr(pocket, "incremental_column", None)),
            creator_bearer, **group_context)
        await refuse_pocket_over_row_limit(
            db, model.id, defining_sql, tenant_id=current_user.tenant_id,
            bearer=creator_bearer, **group_context,
        )
        updates["query_fingerprint"] = validation.get("query_fingerprint") or ""
        rebuilt_predicates = _predicates_from_validation(validation)
        updates["predicate_set_hash"] = predicate_set_hash(rebuilt_predicates)
        # A definition edit changes the physical generation and clears both
        # axes.  The next matcher proof may establish eligibility, but it may
        # never make this old physical table fresh; only a successful rebuild
        # may do that.
        updates.update(
            status="stale",
            failure_reason=None,
            population_eligibility="unknown",
            population_eligibility_reason=None,
            population_proof_fingerprint=None,
            row_manifest=None,
            active_refresh_run_id=None,
            built_for_version_id=None,
            built_for_epoch=None,
        )

    return updates, rebuilt_predicates


async def _apply_pocket_definition_update(
    db,
    *,
    pocket: PocketDefinition,
    pocket_id: UUID,
    updates: dict,
    rebuilt_predicates: list[dict] | None,
) -> None:
    """Apply an already validated definition edit and its authoritative rows."""
    await db.refresh(pocket)
    if getattr(pocket, "retired_at", None) is not None:
        raise HTTPException(status_code=409, detail="The pocket was retired; refresh the pocket list.")
    for key, value in updates.items():
        if hasattr(pocket, key):
            setattr(pocket, key, value)
    if rebuilt_predicates is None:
        return
    await db.execute(
        delete(PocketPredicate).where(
            PocketPredicate.pocket_definition_id == pocket_id
        )
    )
    for predicate in rebuilt_predicates:
        db.add(PocketPredicate(
            pocket_definition_id=pocket_id,
            column_name=predicate["column_name"],
            operator=predicate["operator"],
            value_json=predicate_value_json(predicate),
        ))


@asynccontextmanager
async def _pocket_definition_conflicts(db):
    """Turn a constraint the pocket definition edit inside breaks into its
    client error, and roll the edit back.

    The session flushes pending edits on any later read or on the audit
    write, so the whole edit runs inside this boundary, not only its commit.

    Bug-8909: distinguish a NOT NULL violation (a PATCH that sent an explicit
    null for a required column) from the identity-duplicate conflict. The
    original catch-all surfaced both as the same 409 "same query shape"
    message, which misled the caller into thinking a duplicate existed when
    the real problem was a null value on a required field.
    """
    try:
        yield
    except IntegrityError as exc:
        await db.rollback()
        exc_text = str(getattr(exc, "orig", exc)).lower()
        if "not-null" in exc_text or "not_null" in exc_text or "notnull" in exc_text or "null value" in exc_text:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    "A required pocket field was set to null. Check that "
                    "all required fields (ttl_days, defining_sql, etc.) "
                    "have valid values."
                ),
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "A pocket with the same query shape and predicate set already "
                "exists for this model."
            ),
        ) from exc


async def _commit_pocket_definition_write(
    db, current_user: CurrentUser, pocket: PocketDefinition,
    project_id: UUID, model_id: UUID, **audit_detail,
) -> None:
    """Commit a pocket definition edit and its audit record together.

    Called inside :func:`_pocket_definition_conflicts`. The edit is flushed
    before the audit record is added, so a constraint the edit breaks stays
    its own client error instead of a failure of the audit write. A failure
    to write the record still fails the edit.
    """
    await db.flush()
    await _audit_pocket(
        db, current_user, "pocket.update", pocket, project_id, model_id,
        **audit_detail,
    )
    await db.commit()


@router.post(
    "/{pocket_id}/compound-edit",
    response_model=PocketDefinitionResponse,
    dependencies=[require_role("modeler")],
)
async def compound_edit_pocket(
    project_id: UUID,
    model_id: UUID,
    pocket_id: UUID,
    body: PocketCompoundEdit,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PocketDefinitionResponse:
    """Apply definition and refresh policy in one tenant transaction.

    Drawer history replays this endpoint so one compound edit has one commit,
    one cache invalidation boundary, and one revision delta.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        pocket = await load_scoped_record(db, PocketDefinition, pocket_id, model_id=model_id)
        if pocket is None:
            raise HTTPException(status_code=404, detail="Pocket not found")
        # Bug-13306: preparation validates and counts the slice on the source;
        # take the model lock only afterwards, as update_pocket does.
        updates, rebuilt_predicates = await _prepare_pocket_definition_update(
            db,
            model=model,
            pocket=pocket,
            body=body.definition,
            current_user=current_user,
        )
        await acquire_model_definition_lock(db, model_id)
        async with _pocket_definition_conflicts(db):
            await _apply_pocket_definition_update(
                db,
                pocket=pocket,
                pocket_id=pocket_id,
                updates=updates,
                rebuilt_predicates=rebuilt_predicates,
            )
            policy_data = body.policy.model_dump()
            policy = (await db.execute(select(PocketRefreshPolicy).where(
                PocketRefreshPolicy.pocket_definition_id == pocket_id,
            ))).scalar_one_or_none()
            if policy is None:
                policy = PocketRefreshPolicy(pocket_definition_id=pocket_id, **policy_data)
                db.add(policy)
            else:
                for key, value in policy_data.items():
                    setattr(policy, key, value)
            await _commit_pocket_definition_write(
                db, current_user, pocket, project_id, model_id,
                fields=sorted(updates), refresh_policy=body.policy.model_dump(mode="json"),
            )
        result = await db.execute(select(PocketDefinition).where(
            PocketDefinition.id == pocket_id,
            PocketDefinition.model_id == model_id,
        ).options(
            selectinload(PocketDefinition.predicates),
            selectinload(PocketDefinition.refresh_policy_row),
        ))
        return PocketDefinitionResponse.model_validate(result.scalar_one())


@router.patch(
    "/{pocket_id}",
    response_model=PocketDefinitionResponse,
    dependencies=[require_role("modeler")],
)
async def update_pocket(
    project_id: UUID,
    model_id: UUID,
    pocket_id: UUID,
    body: PocketDefinitionUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PocketDefinitionResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        pocket = await load_scoped_record(db, PocketDefinition, pocket_id, model_id=model_id)
        if pocket is None:
            raise HTTPException(status_code=404, detail="Pocket not found")

        updates, rebuilt_predicates = await _prepare_pocket_definition_update(
            db,
            model=model,
            pocket=pocket,
            body=body,
            current_user=current_user,
        )
        await acquire_model_definition_lock(db, model_id)
        async with _pocket_definition_conflicts(db):
            await _apply_pocket_definition_update(
                db,
                pocket=pocket,
                pocket_id=pocket_id,
                updates=updates,
                rebuilt_predicates=rebuilt_predicates,
            )

            # Bug-6108: the scheduler's refresh_due_pockets query reads the
            # PocketRefreshPolicy child row (enabled + cron), NOT pocket.refresh_cron
            # (a deprecated column). A PATCH that changed the schedule must therefore
            # update the policy row, mirroring create (Bug-5199) and the PUT
            # /refresh/policy endpoint — otherwise the schedule change never takes
            # effect. Sync only when the schedule fields were actually touched.
            #
            # Bug-6811: the child PocketRefreshPolicy row is the single source of
            # truth for schedule state (the scheduler reads it, PUT /refresh/policy
            # writes it). A PATCH that sets refresh_policy="schedule" without also
            # supplying refresh_cron must NOT overwrite the child row's cron with
            # the parent's stale/None value. Use the child row's existing cron when
            # the PATCH did not supply a new one.
            if "refresh_policy" in updates or "refresh_cron" in updates:
                policy_row = (
                    await db.execute(
                        select(PocketRefreshPolicy).where(
                            PocketRefreshPolicy.pocket_definition_id == pocket_id
                        )
                    )
                ).scalar_one_or_none()
                if pocket.refresh_policy == "schedule":
                    # Determine the effective cron: prefer the PATCH-supplied value,
                    # fall back to the child row's existing value, then the
                    # deprecated parent column (last resort).
                    effective_cron = (
                        updates.get("refresh_cron")
                        or (policy_row.cron_expression if policy_row else None)
                        or pocket.refresh_cron
                    )
                    if effective_cron:
                        if policy_row is None:
                            db.add(PocketRefreshPolicy(
                                pocket_definition_id=pocket_id,
                                cron_expression=effective_cron,
                                is_enabled=True,
                            ))
                        else:
                            policy_row.cron_expression = effective_cron
                            policy_row.is_enabled = True
                elif policy_row is not None:
                    # Switched away from a scheduled refresh — stop the sweep from
                    # firing on the stale cron instead of leaving it enabled.
                    policy_row.is_enabled = False

            # Keep the identity conflict contract shared with compound history
            # edits: the same partial unique index must produce the same 409 and
            # rollback rather than leaking a raw IntegrityError.
            await _commit_pocket_definition_write(
                db, current_user, pocket, project_id, model_id, fields=sorted(updates),
            )
        result = await db.execute(
            select(PocketDefinition)
            .where(PocketDefinition.id == pocket_id, PocketDefinition.model_id == model_id)
            .options(
                selectinload(PocketDefinition.predicates),
                selectinload(PocketDefinition.refresh_policy_row),
            )
        )
        return PocketDefinitionResponse.model_validate(result.scalar_one())


@router.post(
    "/{pocket_id}/refresh",
    response_model=PocketRefreshRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[require_role("modeler")],
)
async def refresh_pocket(
    project_id: UUID,
    model_id: UUID,
    pocket_id: UUID,
    background_tasks: BackgroundTasks,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PocketRefreshRunResponse:
    """Queue the refresh and return 202 immediately.

    A manual refresh runs a full CTAS over the pocket's slice, which can take
    far longer than a Cloud Run request timeout for a large pocket. Rather than
    block the request on materialisation, this creates a ``queued``
    :class:`PocketRefreshRun` synchronously, schedules the actual refresh on a
    background task (which adopts the same run row), and returns 202 with the
    run id. Clients poll ``GET .../refresh/runs`` (or the run's status) until it
    reaches ``completed``/``failed``.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        pocket = await load_scoped_record(db, PocketDefinition, pocket_id, model_id=model_id)
        if pocket is None:
            raise HTTPException(status_code=404, detail="Pocket not found")
        run = PocketRefreshRun(
            pocket_definition_id=pocket_id,
            refresh_mode="manual",
            status="queued",
            triggered_by="api",
        )
        db.add(run)
        await db.commit()
        await db.refresh(run)
        run_id = run.id

        # Starlette awaits async background tasks within the event loop AFTER the
        # response is sent, so the heavy CTAS no longer holds the request open
        # (the Cloud Run timeout risk in F-005-23). The task opens its own DB
        # session and adopts this queued run via existing_run_id.
        background_tasks.add_task(
            _run_pocket_refresh_in_background,
            current_user.tenant_id,
            pocket_id,
            run_id,
            current_user.raw_token or None,
            model_id=model_id,
        )
        return PocketRefreshRunResponse.model_validate(run)


@router.get("/{pocket_id}/refresh/runs", response_model=list[PocketRefreshRunResponse])
async def list_pocket_runs(
    project_id: UUID,
    model_id: UUID,
    pocket_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> list[PocketRefreshRunResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        pocket = await load_scoped_record(db, PocketDefinition, pocket_id, model_id=model_id)
        if pocket is None:
            raise HTTPException(status_code=404, detail="Pocket not found")

        result = await db.execute(
            select(PocketRefreshRun)
            .where(PocketRefreshRun.pocket_definition_id == pocket_id)
            .order_by(PocketRefreshRun.started_at.desc())
            .limit(100)
        )
        return [PocketRefreshRunResponse.model_validate(r) for r in result.scalars().all()]


@router.delete(
    "/{pocket_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("admin")],
)
async def delete_pocket(
    project_id: UUID,
    model_id: UUID,
    pocket_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        pocket = await load_scoped_record(db, PocketDefinition, pocket_id, model_id=model_id)
        if pocket is None:
            raise HTTPException(status_code=404, detail="Pocket not found")
        # Capture the scalar before any rollback can expire the ORM identity
        # map. The failure path below must remain safe even when a real
        # AsyncSession would raise while lazily reading ``pocket.id`` after
        # rollback (Bug-8579).
        pocket_id_scalar = pocket.id

        try:
            # Bug-9430: serialize destructive delete with the same dedicated
            # per-pocket lock held across refresh CTAS/streaming. An in-flight
            # refresh is a retryable conflict, never a partially deleted
            # pocket.
            async with pocket_refresh_lock(db, pocket_id_scalar):
                # Recorded before the storage is dropped: a failed audit write
                # leaves the pocket and its table in place.
                await _audit_pocket(db, current_user, "pocket.delete", pocket, project_id, model_id)
                try:
                    await drop_pocket_storage(pocket, db)
                except Exception as exc:
                    # Bug-8579: a storage-drop failure is not success. Keep the
                    # metadata and physical identity intact so the operator or
                    # reclamation sweep can retry; return the established
                    # retryable service error instead of swallowing evidence.
                    await db.rollback()
                    logger.exception(
                        "Pocket %s delete could not reclaim physical storage; "
                        "metadata was retained for retry",
                        pocket_id_scalar,
                    )
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail=(
                            "Pocket storage could not be reclaimed. The pocket "
                            "was not deleted; retry after the target is available."
                        ),
                    ) from exc

                await db.delete(pocket)
                await db.commit()
        except PocketRefreshInFlightError as exc:
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        # Bug-8581: mechanism 2 of the result-cache invalidation contract
        # (shared/cache/result_cache.py) — clear the receiving replica NOW so the
        # operator who just deleted a pocket does not keep seeing route_type=pocket
        # with its id on the very next query. Mechanism 1 (the pocket_generation
        # component of the cache key) is what makes the invalidation correct
        # across replicas; this call is the immediate single-replica half, exactly
        # as deploy/undeploy/revert and the row-security mutations do it.
        # Best-effort by contract: the delete has already committed and must not
        # fail on an unreachable query-router.
        await _evict_query_router_cache(model_id, current_user.tenant_id)
        return None


# ---------------------------------------------------------------------------
# Refresh policy (schedule) — 1:1 with PocketDefinition
# ---------------------------------------------------------------------------


@router.get("/{pocket_id}/refresh/policy", response_model=PocketRefreshPolicyResponse)
async def get_pocket_refresh_policy(
    project_id: UUID,
    model_id: UUID,
    pocket_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> PocketRefreshPolicyResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        pocket = await load_scoped_record(db, PocketDefinition, pocket_id, model_id=model_id)
        if pocket is None:
            raise HTTPException(status_code=404, detail="Pocket not found")

        result = await db.execute(
            select(PocketRefreshPolicy).where(
                PocketRefreshPolicy.pocket_definition_id == pocket_id
            )
        )
        policy = result.scalar_one_or_none()
        if policy is None:
            raise HTTPException(status_code=404, detail="Refresh policy not configured")
        return PocketRefreshPolicyResponse.model_validate(policy)


@router.put(
    "/{pocket_id}/refresh/policy",
    response_model=PocketRefreshPolicyResponse,
    dependencies=[require_role("modeler")],
)
async def upsert_pocket_refresh_policy(
    project_id: UUID,
    model_id: UUID,
    pocket_id: UUID,
    body: PocketRefreshPolicyUpsert,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PocketRefreshPolicyResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        pocket = await load_scoped_record(db, PocketDefinition, pocket_id, model_id=model_id)
        if pocket is None:
            raise HTTPException(status_code=404, detail="Pocket not found")
        if getattr(pocket, "retired_at", None) is not None:
            raise HTTPException(status_code=409, detail="The pocket was retired; refresh the pocket list.")
        pocket.creation_origin = "manual"

        result = await db.execute(
            select(PocketRefreshPolicy).where(
                PocketRefreshPolicy.pocket_definition_id == pocket_id
            )
        )
        policy = result.scalar_one_or_none()
        if policy is None:
            policy = PocketRefreshPolicy(
                pocket_definition_id=pocket_id, **body.model_dump()
            )
            db.add(policy)
        else:
            for k, v in body.model_dump().items():
                setattr(policy, k, v)
        await _audit_pocket(
            db, current_user, "pocket.refresh_policy_update", pocket, project_id, model_id,
            refresh_policy=body.model_dump(mode="json"),
        )
        await db.commit()
        await db.refresh(policy)
        return PocketRefreshPolicyResponse.model_validate(policy)


# ---------------------------------------------------------------------------
# Validate + dry-run (authoring-time helpers) — routed via the query-router
# ---------------------------------------------------------------------------


async def _route_query(
    model_id: UUID,
    sql: str,
    bearer: str,
    timeout_s: float = 60.0,
    *, fact_group_id: UUID | None = None,
) -> dict:
    """POST the SQL to the query-router's /execute endpoint.

    Bug-8453: raises :class:`RowSecurityDeniedError` on the deny-all sentinel.
    A denial rewrites the query to ``... WHERE 0 = 1``, over which the dry-run's
    ``SELECT COUNT(*)`` still returns a row containing **0** — so without this
    the modeller is shown an authoritative "this pocket would hold 0 rows" that
    is not a measurement at all, and could size or reject a pocket on it.
    """
    url = f"{_settings.QUERY_ROUTER_URL}/api/v1/execute"
    # Bug-13236: the router waits on the source; end this task's read-only
    # metadata transactions first so they hold no locks meanwhile.
    await release_task_sessions()
    headers = {"Authorization": f"Bearer {bearer}"}
    body = {
        "model_id": str(model_id),
        "raw_query": sql,
        "protocol": "jdbc",
        "dialect": "postgres",
        "client_kind": "maintenance",
    }
    if fact_group_id is not None:
        body["fact_group_id"] = str(fact_group_id)
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        resp = await client.post(url, json=body, headers=headers)
        if resp.status_code >= 400:
            detail = router_refusal_text(resp)
            raise ValueError(detail)
        payload = resp.json()
        # Bug-8453: classify through the shared execute contract, never by
        # inspecting the returned rows.
        if execute_response_denied_all(payload):
            raise RowSecurityDeniedError(
                "Row-level security denied access to every row for this query."
            )
        return payload


@router.post(
    "/validate",
    response_model=PocketValidateResponse,
    dependencies=[require_role("modeler")],
)
async def validate_pocket_sql(
    project_id: UUID,
    model_id: UUID,
    body: PocketValidateRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PocketValidateResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        if body.fact_group_id is not None:
            await ensure_ref_in_model(db, FactGroup, ref_id=body.fact_group_id,
                model_id=model_id, project_id=project_id, field_name="fact_group_id")
        group_context = {"fact_group_id": body.fact_group_id} if body.fact_group_id is not None else {}

        sql = (body.defining_sql or "").strip().rstrip(";").strip()
        if not sql:
            return PocketValidateResponse(ok=False, stage="parse", error="SQL is empty")

        # Bug-5898: validate target_id when supplied — same checks as create
        # (target ownership + source/target connector compatibility), so a
        # "validated" pocket cannot be rejected later by save for a reason
        # validate never looked at.
        if body.target_id is not None:
            target = await load_scoped_record(
                db, DataTarget, body.target_id, model_id=model_id
            )
            if target is None:
                return PocketValidateResponse(
                    ok=False, stage="parse",
                    error="Invalid target_id for this model.",
                )
            combo_error = await _pocket_combo_error(
                db, model_id, target, project_id=project_id
            )
            if combo_error is not None:
                return PocketValidateResponse(ok=False, stage="parse", error=combo_error)

        try:
            validation = await _validate_via_router(
                model_id, sql, current_user.raw_token, **group_context
            )
        except RouterUnavailableError as exc:
            # Bug-8162: ``ok=false, stage="parse"`` states a verdict on the
            # user's SQL. An unreachable validator has no verdict, so this
            # leaves the 200 envelope entirely and answers 503 — the same
            # "unknown, retry" signal create/update give.
            raise _router_unavailable_http(exc) from exc
        except ValueError as exc:
            return PocketValidateResponse(ok=False, stage="parse", error=str(exc))

        if not validation.get("ok"):
            errors = validation.get("errors") or []
            return PocketValidateResponse(
                ok=False,
                stage="parse",
                error="; ".join(errors) if errors else "SQL validation failed.",
            )

        slug = (getattr(model, "slug", "") or "").lower()
        violations = _check_pocket_structure(validation, slug)
        if violations:
            return PocketValidateResponse(
                ok=False,
                stage="subset",
                error="; ".join(v.message for v in violations),
                violations=violations,
            )

        try:
            # The shared grammar refused a real row cap. SQLGlot replaces an
            # unbounded LIMIT ALL/NULL as well, without touching literal text.
            probe_sql = sqlglot.parse_one(sql, read="postgres").limit(1).sql(dialect="postgres")
            result = await _route_query(model_id, probe_sql, current_user.raw_token, **group_context)
            columns = result.get("columns")
        except RowSecurityDeniedError:
            # Bug-8453 [fail closed]: do NOT certify the SQL as validated when
            # the probe never actually read a row. Certifying here would let a
            # pocket be authored and saved on the strength of a read that row
            # security refused.
            return PocketValidateResponse(
                ok=False,
                stage="row_security",
                error=(
                    "Row-level security denies your account access to every row "
                    "of this model, so the validation probe could not read any "
                    "data. This is a permissions restriction, not a problem with "
                    "the SQL. Ask an administrator to grant access, or validate "
                    "from an account with access to this data."
                ),
            )
        except Exception as exc:
            return PocketValidateResponse(ok=False, stage="probe", error=str(exc))

        return PocketValidateResponse(ok=True, stage="probe", columns=columns)


@router.post(
    "/dry-run",
    response_model=PocketDryRunResponse,
    dependencies=[require_role("modeler")],
)
async def dry_run_pocket_sql(
    project_id: UUID,
    model_id: UUID,
    body: PocketDryRunRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PocketDryRunResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        if body.fact_group_id is not None:
            await ensure_ref_in_model(db, FactGroup, ref_id=body.fact_group_id,
                model_id=model_id, project_id=project_id, field_name="fact_group_id")
        group_context = {"fact_group_id": body.fact_group_id} if body.fact_group_id is not None else {}

        sql = (body.defining_sql or "").strip().rstrip(";").strip()
        if not sql:
            return PocketDryRunResponse(ok=False, error="SQL is empty")

        # Bug-5898: validate target_id when supplied — same checks as create.
        if body.target_id is not None:
            target = await load_scoped_record(
                db, DataTarget, body.target_id, model_id=model_id
            )
            if target is None:
                return PocketDryRunResponse(ok=False, error="Invalid target_id for this model.")
            combo_error = await _pocket_combo_error(
                db, model_id, target, project_id=project_id
            )
            if combo_error is not None:
                return PocketDryRunResponse(ok=False, error=combo_error)

        # Bug-5898: run subset validation before the count probe so dry-run
        # rejects SQL that create/update would also reject.
        try:
            validation = await _validate_via_router(
                model_id, sql, current_user.raw_token, **group_context
            )
        except RouterUnavailableError as exc:
            # Bug-8162: same as the validate endpoint — no verdict to report.
            raise _router_unavailable_http(exc) from exc
        except ValueError as exc:
            return PocketDryRunResponse(ok=False, error=str(exc))
        if not validation.get("ok"):
            errors = validation.get("errors") or []
            return PocketDryRunResponse(
                ok=False,
                error="; ".join(errors) if errors else "SQL validation failed.",
            )
        slug = (getattr(model, "slug", "") or "").lower()
        violations = _check_pocket_structure(validation, slug)
        if violations:
            return PocketDryRunResponse(
                ok=False,
                error="; ".join(v.message for v in violations),
            )

        started = time.monotonic()
        try:
            row_count = await measure_pocket_rows(
                _route_query, model_id, sql, current_user.raw_token, **group_context,
            )
        except RowSecurityDeniedError:
            # Bug-8453 [wrong-number guard]: COUNT(*) over `WHERE 0 = 1`
            # returns 0. Reporting ok=True/row_count=0 would present a
            # permissions denial as a measured pocket size.
            return PocketDryRunResponse(
                ok=False,
                error=(
                    "Row-level security denies your account access to every row "
                    "of this model, so the pocket size could not be measured. "
                    "The result is NOT zero rows — it is unknown from your "
                    "account. Ask an administrator to grant access, or dry-run "
                    "from an account with access to this data."
                ),
            )
        except Exception as exc:
            return PocketDryRunResponse(ok=False, error=str(exc))

        elapsed_ms = int((time.monotonic() - started) * 1000)
        return PocketDryRunResponse(ok=True, row_count=row_count, elapsed_ms=elapsed_ms)
