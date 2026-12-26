"""
Aggregate refresh policy + run history routes.
"""
from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from shared.audit.logger import audit_required
from shared.auth.project_access import load_scoped_record
from shared.db.models import (
    AggregateDefinition,
    AggregateRefreshPolicy,
    AggregateRefreshRun,
)
from shared.db.session import get_tenant_db
from shared.schemas.pydantic_models import (
    RefreshPolicyCreate,
    RefreshPolicyResponse,
    RefreshRunResponse,
)
from src.api._aggregate_incremental_options import IncrementalOptions, incremental_options
from src.api._scope import ensure_model_in_project
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/aggregates/{agg_id}/refresh",
    tags=["refresh"],
)

# Model-level refresh runs (all aggregates combined)
model_refresh_router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/refresh",
    tags=["refresh"],
)


# Bug-8870: the cloned ``_get_scoped_model`` replaced with
# ``_scope.ensure_model_in_project``. Thin positional wrapper kept to avoid
# rewriting every call site in one lane.


async def _get_scoped_aggregate(
    db, project_id: UUID, model_id: UUID, agg_id: UUID
) -> AggregateDefinition:
    """Prove the full project -> model -> aggregate chain before any read or write.

    Bug-8786: these handlers took ``project_id`` and ``model_id`` as path
    parameters and never used them, querying by ``agg_id`` alone. RBAC gates the
    caller's ROLE (Bug-7891) but not resource ownership, so a same-tenant caller
    authorised for one project could read or mutate another project's refresh
    policy and run history purely by substituting IDs.

    404 rather than 403 on a mismatch: confirming the resource exists elsewhere
    in the tenant would itself leak cross-project information.
    """
    await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
    agg = await load_scoped_record(db, AggregateDefinition, agg_id, model_id=model_id)
    if agg is None:
        raise HTTPException(status_code=404, detail="Aggregate not found")
    return agg


async def _get_policy(
    db, agg_id: UUID, *, for_update: bool = False,
) -> AggregateRefreshPolicy | None:
    statement = select(AggregateRefreshPolicy).where(
        AggregateRefreshPolicy.aggregate_definition_id == agg_id
    )
    if for_update:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    result = await db.execute(statement)
    return result.scalar_one_or_none()


def _policy_conflict() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Refresh policy changed. Reload the current policy and reapply your changes.",
    )


@router.get(
    "/incremental-options",
    response_model=IncrementalOptions,
    dependencies=[require_role("modeler")],
)
async def get_incremental_options(
    project_id: UUID,
    model_id: UUID,
    agg_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> IncrementalOptions:
    async for db in get_tenant_db(current_user.tenant_id):
        aggregate = await _get_scoped_aggregate(db, project_id, model_id, agg_id)
        policy = await _get_policy(db, agg_id)
        return await incremental_options(
            db, aggregate,
            column_name=(policy.incremental_column or "") if policy else "",
            column_id=policy.incremental_column_id if policy else None,
        )


@router.post(
    "/policy",
    response_model=RefreshPolicyResponse,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "Refresh policy changed since it was read."}},
    dependencies=[require_role("modeler")],
)
async def upsert_refresh_policy(
    project_id: UUID,
    model_id: UUID,
    agg_id: UUID,
    body: RefreshPolicyCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> RefreshPolicyResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        aggregate = await _get_scoped_aggregate(db, project_id, model_id, agg_id)
        values = body.model_dump(exclude={"expected_policy"})
        selected = None
        if body.refresh_mode == "incremental":
            choices = await incremental_options(
                db, aggregate,
                column_name=body.incremental_column or "",
                column_id=body.incremental_column_id,
            )
            selected = next(
                (column for column in choices.columns if column.id == choices.selected_column_id),
                None,
            )
        # Check the editor's baseline under the same row lock held through
        # the write. Reconciliation can withdraw the declaration during validation.
        policy = await _get_policy(db, agg_id, for_update=True)
        conditional = "expected_policy" in body.model_fields_set
        expected = body.expected_policy
        if conditional:
            if expected is None:
                if policy is not None:
                    raise _policy_conflict()
            elif (
                policy is None
                or policy.id != expected.id
                or policy.updated_at != expected.updated_at
                # A withdrawal must conflict even if the timestamps coincide.
                or policy.incremental_append_only != expected.incremental_append_only
            ):
                raise _policy_conflict()

        if body.refresh_mode == "incremental":
            if selected is None:
                raise HTTPException(
                    status_code=422,
                    detail="Only new rows requires an eligible timestamp column from the aggregate grain "
                           "and a supported source and target.",
                )
            if not body.incremental_append_only and (
                policy is None or policy.refresh_mode != "incremental"
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Only an existing inactive policy can keep the incremental "
                           "method without an append-only declaration.",
                )
            values.update(incremental_column_id=selected.id, incremental_column=selected.name)
        else:
            values.update(incremental_column_id=None, incremental_column=None)
        if policy is None and conditional:
            # A missing row cannot be locked. Use the unique aggregate key to
            # enforce an unconfigured baseline even if another request creates it.
            result = await db.execute(
                insert(AggregateRefreshPolicy)
                .values(aggregate_definition_id=agg_id, **values)
                .on_conflict_do_nothing(index_elements=[AggregateRefreshPolicy.aggregate_definition_id])
                .returning(AggregateRefreshPolicy)
            )
            policy = result.scalar_one_or_none()
            if policy is None:
                raise _policy_conflict()
        elif policy is None:
            policy = AggregateRefreshPolicy(
                aggregate_definition_id=agg_id, **values
            )
            db.add(policy)
        else:
            for k, v in values.items():
                setattr(policy, k, v)
        # The append-only declaration changes how stored numbers are refreshed,
        # so every policy write names who made it.
        await audit_required(
            db, action="aggregate.refresh_policy_update", severity="warn",
            actor_email=current_user.email, target_type="aggregate",
            target_id=agg_id, target_name=aggregate.physical_table_name,
            detail={
                "project_id": str(project_id), "model_id": str(model_id),
                **{k: str(v) if isinstance(v, UUID) else v for k, v in values.items()},
            },
        )
        await db.commit()
        await db.refresh(policy)
        return RefreshPolicyResponse.model_validate(policy)


@router.get(
    "/policy",
    response_model=RefreshPolicyResponse,
    dependencies=[require_role("modeler")],
)
async def get_refresh_policy(
    project_id: UUID,
    model_id: UUID,
    agg_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> RefreshPolicyResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await _get_scoped_aggregate(db, project_id, model_id, agg_id)
        policy = await _get_policy(db, agg_id)
        if policy is None:
            raise HTTPException(status_code=404, detail="Refresh policy not configured")
        return RefreshPolicyResponse.model_validate(policy)


def _serialize_run(
    run: AggregateRefreshRun,
    physical_table_name: str | None,
) -> RefreshRunResponse:
    duration_ms: int | None = None
    if run.completed_at is not None and run.started_at is not None:
        duration_ms = int((run.completed_at - run.started_at).total_seconds() * 1000)
    return RefreshRunResponse(
        id=run.id,
        aggregate_definition_id=run.aggregate_definition_id,
        aggregate_table=physical_table_name,
        refresh_mode=run.refresh_mode,
        status=run.status,
        started_at=run.started_at,
        completed_at=run.completed_at,
        duration_ms=duration_ms,
        rows_written=run.rows_written,
        bytes_processed=run.bytes_processed,
        error_message=run.error_message,
        triggered_by=run.triggered_by,
    )


@router.get(
    "/runs",
    response_model=list[RefreshRunResponse],
    dependencies=[require_role("modeler")],
)
async def list_refresh_runs(
    project_id: UUID,
    model_id: UUID,
    agg_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[RefreshRunResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        agg_def = await _get_scoped_aggregate(db, project_id, model_id, agg_id)
        table_name = agg_def.physical_table_name
        result = await db.execute(
            select(AggregateRefreshRun)
            .where(AggregateRefreshRun.aggregate_definition_id == agg_id)
            .order_by(AggregateRefreshRun.started_at.desc(), AggregateRefreshRun.id.desc())
            .limit(100)
        )
        return [_serialize_run(r, table_name) for r in result.scalars().all()]


@model_refresh_router.get(
    "/runs",
    response_model=list[RefreshRunResponse],
    dependencies=[require_role("modeler")],
)
async def list_model_refresh_runs(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[RefreshRunResponse]:
    """Return all refresh runs across all aggregates for the model, newest first."""
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        aggs_result = await db.execute(
            select(AggregateDefinition.id, AggregateDefinition.physical_table_name).where(
                AggregateDefinition.model_id == model_id
            )
        )
        table_by_id: dict[UUID, str] = {row[0]: row[1] for row in aggs_result.all()}
        if not table_by_id:
            return []
        result = await db.execute(
            select(AggregateRefreshRun)
            .where(AggregateRefreshRun.aggregate_definition_id.in_(list(table_by_id.keys())))
            .order_by(AggregateRefreshRun.started_at.desc(), AggregateRefreshRun.id.desc())
            .limit(200)
        )
        return [
            _serialize_run(r, table_by_id.get(r.aggregate_definition_id))
            for r in result.scalars().all()
        ]
