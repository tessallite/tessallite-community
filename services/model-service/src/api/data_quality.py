"""Data-quality authoring, addition-time checks, and violation history."""
from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select

from shared.auth.project_access import load_scoped_record
from shared.data_quality.validator import (
    CHECK_FAILURE_FALLBACK, check_failure_reasons, check_new_rule, sync_rule_health, validate_rule_config,
)
from shared.data_quality.model_query import target_data_type
from shared.semantic.model_alerts import CATEGORY_DATA_QUALITY, OBJECT_DATA_QUALITY_RULE, resolve_alert
from shared.db.models import (
    DataQualityRule,
    DataQualityViolation,
    Dimension,
    Measure,
    ModelColumn,
)
from shared.db.session import get_tenant_db
from shared.schemas.pydantic_models import (
    DataQualityRuleCreate,
    DataQualityRuleResponse,
    DataQualityRuleUpdate,
    DataQualityViolationResponse,
)
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role
from src.api._model_lock import acquire_model_definition_lock
from src.api._scope import ensure_target_in_model
from src.api._scope import ensure_model_in_project
from src.api._stored_samples import visible_stored_sample_targets

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/data-quality-rules",
    tags=["data-quality"],
)

# The ORM class that OWNS each ``target_type`` a data-quality rule may name.
#
# Keys must stay identical to ``_DQ_TARGET_TYPES`` in
# ``shared/schemas/domains/governance_advanced.py`` — the request schema's own
# vocabulary. ``tests/test_body_fk_scope_p3c.py`` pins the two sets
# equal, so adding a target type to the schema without teaching this map fails
# the suite rather than reaching ``ensure_target_in_model`` as an unrecognised
# type (which fails closed, but as a 422 the modeller cannot act on).
#
# Every value is a real entity: unlike glossary attachments there is no id-less
# "concept" target here, so ``None`` never appears and a rule always names a row.
_DQ_RULE_TARGETS: dict[str, type] = {
    "dimension": Dimension,
    "measure": Measure,
    "column": ModelColumn,
}


def _not_found(msg: str = "Not found") -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=msg)




async def _validate_for_save(db, rule: DataQualityRule, config: dict | None) -> None:
    try:
        data_type = await target_data_type(rule, db)
        validate_rule_config(rule.rule_type, config, data_type=data_type)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("", response_model=list[DataQualityRuleResponse], dependencies=[require_role("viewer")])
async def list_rules(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[DataQualityRuleResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        result = await db.execute(
            select(DataQualityRule)
            .where(DataQualityRule.model_id == model_id)
            .order_by(DataQualityRule.created_at)
        )
        targets = await visible_stored_sample_targets(db, model_id, current_user)
        rules = [DataQualityRuleResponse.model_validate(r) for r in result.scalars().all()]
        failed_ids = {rule.id for rule in rules if rule.last_checked_at and rule.last_violation_count is None}
        reasons = await check_failure_reasons(db, model_id, list(failed_ids))
        for rule in rules:
            if rule.id in failed_ids:
                rule.last_check_error = reasons.get(rule.id, CHECK_FAILURE_FALLBACK)
            if (rule.target_type, str(rule.target_id)) not in targets:
                rule.last_violation_count = None
        return rules


@router.post(
    "",
    response_model=DataQualityRuleResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_rule(
    project_id: UUID,
    model_id: UUID,
    body: DataQualityRuleCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> DataQualityRuleResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-7982 finding 7 then 3: auth before lock; DataQualityRule is
        # snapshot-owned (truncate-reinserted on revert).
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock

        # Validate the polymorphic target before adding the rule; the
        # following queries may autoflush the authoring transaction.
        await ensure_target_in_model(
            db,
            target_type=body.target_type,
            target_id=body.target_id,
            model_id=model_id,
            project_id=project_id,
            allowed_targets=_DQ_RULE_TARGETS,
        )

        rule = DataQualityRule(
            model_id=model_id,
            name=body.name,
            target_type=body.target_type,
            target_id=body.target_id,
            rule_type=body.rule_type,
            rule_config=body.rule_config,
            severity=body.severity,
            is_enabled=body.is_enabled,
            block_on_failure=body.block_on_failure,
        )
        await _validate_for_save(db, rule, body.rule_config)
        db.add(rule)
        await db.flush()
        reason = await check_new_rule(rule, db, tenant_id=current_user.tenant_id)
        await db.commit()
        await db.refresh(rule)
        return DataQualityRuleResponse.model_validate(rule).model_copy(update={"last_check_error": reason})


@router.put(
    "/{rule_id}",
    response_model=DataQualityRuleResponse,
    dependencies=[require_role("modeler")],
)
async def update_rule(
    project_id: UUID,
    model_id: UUID,
    rule_id: UUID,
    body: DataQualityRuleUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> DataQualityRuleResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        rule = await load_scoped_record(db, DataQualityRule, rule_id, model_id=model_id)
        if rule is None:
            raise _not_found("Rule not found")
        if body.rule_config is not None and body.rule_config != rule.rule_config:
            await _validate_for_save(db, rule, body.rule_config)
            rule.rule_config = body.rule_config
            rule.last_checked_at = None
            rule.last_violation_count = None
        if body.name is not None:
            rule.name = body.name
        if body.severity is not None:
            rule.severity = body.severity
        if body.is_enabled is not None:
            rule.is_enabled = body.is_enabled
        if body.block_on_failure is not None:
            rule.block_on_failure = body.block_on_failure
        reason = await sync_rule_health(rule, db)
        await db.commit()
        await db.refresh(rule)
        return DataQualityRuleResponse.model_validate(rule).model_copy(update={"last_check_error": reason})


@router.delete(
    "/{rule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_rule(
    project_id: UUID,
    model_id: UUID,
    rule_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        rule = await load_scoped_record(db, DataQualityRule, rule_id, model_id=model_id)
        if rule is None:
            raise _not_found("Rule not found")
        await resolve_alert(db, model_id=model_id, category=CATEGORY_DATA_QUALITY,
                            related_object_type=OBJECT_DATA_QUALITY_RULE, related_object_id=rule_id)
        await db.delete(rule)
        await db.commit()


@router.delete(
    "/{rule_id}/violations",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def clear_violations(
    project_id: UUID,
    model_id: UUID,
    rule_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Keep the rule stable while deleting history. Its saved check result
        # and Model Health finding are retained until the rule is disabled/deleted.
        await acquire_model_definition_lock(db, model_id)
        rule = await load_scoped_record(db, DataQualityRule, rule_id, model_id=model_id)
        if rule is None:
            raise _not_found("Rule not found")
        result = await db.execute(
            select(DataQualityViolation).where(DataQualityViolation.rule_id == rule_id)
        )
        for v in result.scalars().all():
            await db.delete(v)
        await db.commit()


@router.get(
    "/{rule_id}/violations",
    response_model=list[DataQualityViolationResponse],
    dependencies=[require_role("viewer")],
)
async def list_violations(
    project_id: UUID,
    model_id: UUID,
    rule_id: UUID,
    limit: int = 50,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[DataQualityViolationResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        rule = await load_scoped_record(db, DataQualityRule, rule_id, model_id=model_id)
        if rule is None:
            raise _not_found("Rule not found")
        targets = await visible_stored_sample_targets(db, model_id, current_user)
        if (rule.target_type, str(rule.target_id)) not in targets:
            return []
        result = await db.execute(
            select(DataQualityViolation)
            .where(DataQualityViolation.rule_id == rule_id)
            .order_by(DataQualityViolation.detected_at.desc())
            .limit(limit)
        )
        return [DataQualityViolationResponse.model_validate(v) for v in result.scalars().all()]


@router.get(
    "/aggregate-violations",
    response_model=dict[str, int],
    dependencies=[require_role("viewer")],
)
async def aggregate_violation_summary(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> dict[str, int]:
    """Return {aggregate_id: total_violation_count} for all aggregates with violations in this model."""
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        targets = await visible_stored_sample_targets(db, model_id, current_user)
        rule_ids_result = await db.execute(
            select(DataQualityRule.id, DataQualityRule.target_type, DataQualityRule.target_id)
            .where(DataQualityRule.model_id == model_id)
        )
        rule_ids = [rule_id for rule_id, kind, target_id in rule_ids_result.all()
                    if (kind, str(target_id)) in targets]
        if not rule_ids:
            return {}
        rows = await db.execute(
            select(
                DataQualityViolation.aggregate_id,
                func.sum(DataQualityViolation.violation_count).label("total"),
            )
            .where(
                DataQualityViolation.rule_id.in_(rule_ids),
                DataQualityViolation.aggregate_id.is_not(None),
            )
            .group_by(DataQualityViolation.aggregate_id)
        )
        return {str(row.aggregate_id): int(row.total) for row in rows.all()}


@router.get(
    "/pocket-violations",
    response_model=dict[str, int],
    dependencies=[require_role("viewer")],
)
async def pocket_violation_summary(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> dict[str, int]:
    """Return {pocket_id: total_violation_count} for all pockets with violations in this model."""
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        targets = await visible_stored_sample_targets(db, model_id, current_user)
        rule_ids_result = await db.execute(
            select(DataQualityRule.id, DataQualityRule.target_type, DataQualityRule.target_id)
            .where(DataQualityRule.model_id == model_id)
        )
        rule_ids = [rule_id for rule_id, kind, target_id in rule_ids_result.all()
                    if (kind, str(target_id)) in targets]
        if not rule_ids:
            return {}
        rows = await db.execute(
            select(
                DataQualityViolation.pocket_id,
                func.sum(DataQualityViolation.violation_count).label("total"),
            )
            .where(
                DataQualityViolation.rule_id.in_(rule_ids),
                DataQualityViolation.pocket_id.is_not(None),
            )
            .group_by(DataQualityViolation.pocket_id)
        )
        return {str(row.pocket_id): int(row.total) for row in rows.all()}
