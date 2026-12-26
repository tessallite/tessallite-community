"""
Model export route — returns full model definition as JSON.
"""
from __future__ import annotations

from uuid import UUID, uuid4


from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from shared.db.calendar_caption_provenance import (
    calendar_history_caption_ids,
    calendar_level_key,
    generated_year_caption_ids,
    portable_caption_ownership,
)
from shared.db.models import (
    AggregateDefinition,
    DataSource,
    DataTarget,
    Dimension,
    HierarchyDefinition,
    HierarchyLevel,
    HierarchyLevelAttribute,
    Join,
    Measure,
)
from shared.audit.logger import audit_required
from shared.semantic.calendar_types import normalize_calendar_type
from shared.semantic.period_key_encoding import compatibility_error as key_encoding_error
from shared.webhooks.dispatcher import emit_webhook_logged as emit_webhook
from shared.db.session import get_tenant_db
from datetime import datetime, timezone

from shared.schemas.pydantic_models import (
    AggregateDefinitionResponse,
    DataSourceResponse,
    DataTargetResponse,
    DimensionResponse,
    HierarchyExportResponse,
    HierarchyLevelAttributeExportResponse,
    HierarchyLevelExportResponse,
    JoinResponse,
    MeasureResponse,
    ModelExportResponse,
    ModelImportRequest,
    ModelImportResponse,
    ModelResponse,
)
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role
from src.api._model_lock import acquire_model_definition_lock
from src.api.hierarchies import (
    _checked_level_attributes,
    _require_period_date,
    _require_time_kind_for_default,
    _resolve_attribute,
    _validate_calendar_fields,
    _validate_hierarchy_levels,
    _validated_segment_config,
)
from src.api._scope import ensure_model_in_project
from src.api.personas import strip_id_from_personas

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}", tags=["export"]
)


@router.get(
    "/export",
    response_model=ModelExportResponse,
    # Model-DEFINITION export requires a modeler+ binding (user decision
    # 2026-08-19: only the credential-bearing PROJECT export is admin-gated).
    # Bootstrap-free via the binding-only require_role (F-021-04).
    dependencies=[require_role("modeler")],
)
async def export_model(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ModelExportResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)

        sources = (
            await db.execute(select(DataSource).where(DataSource.model_id == model_id))
        ).scalars().all()

        targets = (
            await db.execute(select(DataTarget).where(DataTarget.model_id == model_id))
        ).scalars().all()

        dimensions = (
            await db.execute(
                select(Dimension).where(Dimension.model_id == model_id)
            )
        ).scalars().all()

        measures = (
            await db.execute(select(Measure).where(Measure.model_id == model_id))
        ).scalars().all()

        joins = (
            await db.execute(select(Join).where(Join.model_id == model_id))
        ).scalars().all()

        aggregates = (
            await db.execute(
                select(AggregateDefinition).where(
                    AggregateDefinition.model_id == model_id
                )
            )
        ).scalars().all()

        hierarchy_defs = (
            await db.execute(
                select(HierarchyDefinition)
                .where(HierarchyDefinition.model_id == model_id)
                .order_by(HierarchyDefinition.name)
            )
        ).scalars().all()

        history_caption_ids = {}
        if any((hierarchy.date_config or {}).get("generated_level_keys") for hierarchy in hierarchy_defs):
            history_caption_ids = await calendar_history_caption_ids(db, model_id)
        hierarchy_items: list[HierarchyExportResponse] = []
        for hierarchy in hierarchy_defs:
            levels = (
                await db.execute(
                    select(HierarchyLevel)
                    .where(HierarchyLevel.hierarchy_id == hierarchy.id)
                    .order_by(HierarchyLevel.ordinal)
                )
            ).scalars().all()

            level_items: list[HierarchyLevelExportResponse] = []
            for level in levels:
                level_attrs = (
                    await db.execute(
                        select(HierarchyLevelAttribute)
                        .where(HierarchyLevelAttribute.level_id == level.id)
                        .order_by(HierarchyLevelAttribute.id)
                    )
                ).scalars().all()

                level_items.append(
                    HierarchyLevelExportResponse(
                        id=level.id,
                        hierarchy_id=level.hierarchy_id,
                        name=level.name,
                        ordinal=level.ordinal,
                        key_attribute_id=level.key_attribute_id,
                        key_attribute_source=level.key_attribute_source,
                        description=level.description,
                        time_unit=level.time_unit,
                        allowed_time_calcs=list(level.allowed_time_calcs or []),
                        key_encoding=level.key_encoding,
                        created_at=level.created_at,
                        updated_at=level.updated_at,
                        attributes=[
                            HierarchyLevelAttributeExportResponse(
                                id=attr.id,
                                attribute_id=attr.attribute_id,
                                attribute_source=attr.attribute_source,
                                role=attr.role,
                            )
                            for attr in level_attrs
                        ],
                    )
                )

            hierarchy_items.append(
                HierarchyExportResponse(
                    id=hierarchy.id,
                    model_id=hierarchy.model_id,
                    name=hierarchy.name,
                    type=hierarchy.type,
                    dimension_kind=hierarchy.dimension_kind,
                    description=hierarchy.description,
                    segment_config=hierarchy.segment_config,
                    date_config=portable_caption_ownership(
                        hierarchy.date_config,
                        ((level, level.attributes) for level in level_items),
                        history_caption_ids,
                    ),
                    calendar_type=hierarchy.calendar_type,
                    fiscal_year_start_month=hierarchy.fiscal_year_start_month,
                    is_default_time=bool(hierarchy.is_default_time),
                    created_at=hierarchy.created_at,
                    updated_at=hierarchy.updated_at,
                    levels=level_items,
                )
            )

        response = ModelExportResponse(
            exported_at=datetime.now(timezone.utc),
            model=ModelResponse.model_validate(model),
            sources=[DataSourceResponse.model_validate(s) for s in sources],
            targets=[DataTargetResponse.model_validate(t) for t in targets],
            dimensions=[DimensionResponse.model_validate(d) for d in dimensions],
            measures=[MeasureResponse.model_validate(m) for m in measures],
            joins=[JoinResponse.model_validate(j) for j in joins],
            aggregates=[AggregateDefinitionResponse.model_validate(a) for a in aggregates],
            hierarchies=hierarchy_items,
        )

        # F-022-01/F-022-02: exporting a full model definition is a sensitive
        # data-egress action a compliance officer must be able to reconstruct
        # (who exported which model, and when). Fail closed so an export whose
        # evidence cannot be persisted is refused rather than silently
        # leaving the source without a record.
        await audit_required(
            db, action="model.export", severity="warn",
            actor_email=current_user.email,
            target_type="model", target_id=model.id,
            target_name=model.display_name,
            detail={
                "project_id": str(project_id),
                "counts": {
                    "sources": len(sources),
                    "targets": len(targets),
                    "dimensions": len(dimensions),
                    "measures": len(measures),
                    "joins": len(joins),
                    "aggregates": len(aggregates),
                    "hierarchies": len(hierarchy_items),
                },
            },
        )
        await db.commit()
        await emit_webhook(current_user.tenant_id, "model.export", {
            "model_id": str(model.id),
            "project_id": str(project_id),
            "actor": current_user.email,
        })
        return response


def _date_config_with_ownership_ids(
    hierarchy: HierarchyDefinition | HierarchyExportResponse,
    level_ids: dict[int, UUID] | None = None,
    attribute_ids: dict[tuple[int, UUID], UUID] | None = None,
) -> dict | None:
    """Rebase exact generated keys and captions to the destination identities."""
    config = hierarchy.date_config
    if config is None:
        return config
    owned_levels = config.get("generated_level_keys")
    owned_captions = config.get("generated_year_caption_attribute_ids")
    levels = sorted(hierarchy.levels, key=lambda level: level.ordinal)
    rebased = dict(config)
    if "generated_level_keys" in config and (owned_levels is None or isinstance(owned_levels, list)):
        rebased["generated_level_keys"] = [
            {**key, "id": str(level.ordinal if level_ids is None else level_ids[level.ordinal])}
            for level in levels if (key := calendar_level_key(level)) in (owned_levels or [])
        ]
    rebased.pop("generated_year_caption_attribute_ids", None)
    if attribute_ids is not None and owned_captions:
        captions = [
            str(attribute_ids[level.ordinal, attribute.attribute_id])
            for level in levels
            for attribute in level.attributes
            if generated_year_caption_ids(config, level, (attribute,), owned_captions)
        ]
        if captions:
            rebased["generated_year_caption_attribute_ids"] = sorted(captions)
    return rebased


def _hierarchy_binding(hierarchy: HierarchyDefinition | HierarchyExportResponse) -> tuple:
    """Fields that must agree to keep this hierarchy's existing bindings."""
    date_config = _date_config_with_ownership_ids(hierarchy)
    if date_config is not None and "source_attribute_id" in date_config:
        date_config.setdefault("source_attribute_source", "physical_column")
    return (
        hierarchy.type,
        hierarchy.dimension_kind,
        normalize_calendar_type(hierarchy.calendar_type),
        hierarchy.fiscal_year_start_month,
        date_config,
        hierarchy.segment_config,
        [
            (
                level.ordinal, level.key_attribute_id, level.key_attribute_source,
                level.time_unit, level.key_encoding, set(level.allowed_time_calcs or []),
                sorted((attr.attribute_id, attr.attribute_source, attr.role) for attr in level.attributes),
            )
            for level in sorted(hierarchy.levels, key=lambda level: level.ordinal)
        ],
    )


async def _prepare_hierarchy_replacement(
    db, model_id: UUID, incoming: list[HierarchyExportResponse], actor_email: str,
) -> dict[str, HierarchyDefinition]:
    by_name = {hierarchy.name: hierarchy for hierarchy in incoming}
    if len(by_name) != len(incoming):
        raise HTTPException(status_code=409, detail="The import contains duplicate hierarchy names.")

    existing = (await db.execute(
        select(HierarchyDefinition)
        .where(HierarchyDefinition.model_id == model_id)
        .options(selectinload(HierarchyDefinition.levels).selectinload(HierarchyLevel.attributes))
    )).scalars().all()
    bound_ids = set((await db.execute(
        select(Measure.hierarchy_id).where(Measure.model_id == model_id, Measure.hierarchy_id.is_not(None))
    )).scalars().all())
    retained = {}
    for row in existing:
        replacement = by_name.get(row.name)
        same_binding = replacement is not None and _hierarchy_binding(row) == _hierarchy_binding(replacement)
        bound_to_measure = row.id in bound_ids
        # Keep the existing label-edit contract for measure-bound hierarchies.
        # In a persona grant, a level name identifies the key the reader can use.
        if same_binding and (
            bound_to_measure
            or {level.ordinal: level.name for level in row.levels}
            == {level.ordinal: level.name for level in replacement.levels}
        ):
            retained[row.name] = row
            # Clear the old default before a different row can take its place.
            row.is_default_time = False
        elif bound_to_measure:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Hierarchy '{row.name}' is bound to existing measures. "
                    "Include it with the same calendar and level definitions, or change its measure bindings first."
                ),
            )
        else:
            await strip_id_from_personas(db, actor_email=actor_email, model_id=model_id, object_id=row.id, object_class="hierarchy")
            await db.delete(row)
    await db.flush()
    return retained


@router.post(
    "/import",
    response_model=ModelImportResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[require_role("modeler")],
)
async def import_model_hierarchies(
    project_id: UUID,
    model_id: UUID,
    body: ModelImportRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ModelImportResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Serialize replacement and its measure-binding checks with other
        # writers of the model definition.
        await acquire_model_definition_lock(db, model_id)

        warnings = [
            f"Measure '{measure.name}' was skipped. This endpoint only imports hierarchies."
            for measure in body.measures
        ]
        imported_hierarchies = 0
        imported_levels = 0
        try:
            # Validate the whole import before deleting or inserting hierarchy
            # content, using the same attribute owner as ordinary CRUD.
            for hierarchy in body.hierarchies:
                _validate_calendar_fields(hierarchy.calendar_type, hierarchy.fiscal_year_start_month)
                if hierarchy.segment_config is not None:
                    # Preserve the exported configuration when comparing and retaining bindings.
                    _validated_segment_config(hierarchy.segment_config)
                await _require_period_date(db, project_id=project_id, model_id=model_id, date_config=hierarchy.date_config)
                for field, item_type in (
                    ("generated_level_keys", dict), ("generated_year_caption_attribute_ids", str),
                ):
                    owned = (hierarchy.date_config or {}).get(field)
                    if owned is not None and (
                        not isinstance(owned, list) or any(not isinstance(item, item_type) for item in owned)
                    ):
                        raise HTTPException(status_code=422, detail=(
                            f"Hierarchy '{hierarchy.name}' has invalid {field} in date_config."
                        ))
                if hierarchy.is_default_time:
                    _require_time_kind_for_default(hierarchy.dimension_kind)
                for level in hierarchy.levels:
                    try:
                        key = await _resolve_attribute(
                            db, project_id=project_id, model_id=model_id, attribute_id=level.key_attribute_id,
                            source=level.key_attribute_source, require_dimension_table=False,
                        )
                    except HTTPException as exc:
                        if exc.status_code != 404:
                            raise
                        raise HTTPException(
                            status_code=422,
                            detail=(f"Hierarchy '{hierarchy.name}' level '{level.name}' references "
                                    "a key attribute that does not exist in this model"),
                        ) from exc
                    if level.key_encoding is not None:
                        reason = key_encoding_error(
                            level.key_encoding,
                            time_unit=level.time_unit,
                            key_data_type=key.ref.data_type,
                            hierarchy_kind=hierarchy.dimension_kind,
                            calendar_type=hierarchy.calendar_type,
                            date_config=hierarchy.date_config,
                        )
                        if reason:
                            raise HTTPException(
                                status_code=422,
                                detail=f"Hierarchy '{hierarchy.name}' level '{level.name}': {reason}",
                            )
                    try:
                        await _checked_level_attributes(
                            db, project_id=project_id, model_id=model_id, key_table_id=key.table.id,
                            attributes=level.attributes,
                        )
                    except HTTPException as exc:
                        if exc.status_code != 404:
                            raise
                        raise HTTPException(
                            status_code=422,
                            detail=(f"Hierarchy '{hierarchy.name}' level '{level.name}' references "
                                    "a level attribute that does not exist in this model"),
                        ) from exc

            retained = {}
            if body.replace_hierarchies and "hierarchies" in body.model_fields_set:
                retained = await _prepare_hierarchy_replacement(db, model_id, body.hierarchies, current_user.email)

            for hierarchy in body.hierarchies:
                existing = retained.get(hierarchy.name)
                if existing is None:
                    row = HierarchyDefinition(model_id=model_id, name=hierarchy.name)
                    db.add(row)
                else:
                    row = existing
                row.type = hierarchy.type
                row.dimension_kind = hierarchy.dimension_kind
                row.description = hierarchy.description
                row.segment_config = hierarchy.segment_config
                row.calendar_type = normalize_calendar_type(hierarchy.calendar_type)
                row.fiscal_year_start_month = hierarchy.fiscal_year_start_month
                row.is_default_time = hierarchy.is_default_time
                await db.flush()
                imported_hierarchies += 1

                if existing is not None:
                    # The binding check already matched the levels by ordinal.
                    # Keep their identities while applying the editable labels.
                    levels_by_ordinal = {level.ordinal: level for level in row.levels}
                    date_config = _date_config_with_ownership_ids(
                        hierarchy, {ordinal: level.id for ordinal, level in levels_by_ordinal.items()},
                    )
                    # Retained captions keep their own ownership and row IDs.
                    # A portable copy cannot claim an existing authored caption.
                    captions = (row.date_config or {}).get("generated_year_caption_attribute_ids")
                    if date_config is not None and captions:
                        date_config["generated_year_caption_attribute_ids"] = captions
                    row.date_config = date_config
                    for level in hierarchy.levels:
                        level_row = levels_by_ordinal[level.ordinal]
                        level_row.name = level.name
                        level_row.description = level.description
                    imported_levels += len(hierarchy.levels)
                    await _validate_hierarchy_levels(db, row, project_id=project_id)
                    continue

                level_ids = {}
                attribute_ids = {}
                for level in sorted(hierarchy.levels, key=lambda item: item.ordinal):
                    level_row = HierarchyLevel(
                        hierarchy_id=row.id,
                        name=level.name,
                        ordinal=level.ordinal,
                        key_attribute_id=level.key_attribute_id,
                        key_attribute_source=level.key_attribute_source,
                        description=level.description,
                        time_unit=getattr(level, "time_unit", None),
                        allowed_time_calcs=list(getattr(level, "allowed_time_calcs", []) or []),
                        key_encoding=getattr(level, "key_encoding", None),
                    )
                    db.add(level_row)
                    await db.flush()
                    level_ids[level.ordinal] = level_row.id
                    imported_levels += 1

                    for attribute in level.attributes:
                        attribute_row = HierarchyLevelAttribute(
                            id=uuid4(),
                            level_id=level_row.id,
                            attribute_id=attribute.attribute_id,
                            attribute_source=attribute.attribute_source,
                            role=attribute.role,
                        )
                        db.add(attribute_row)
                        attribute_ids[level.ordinal, attribute.attribute_id] = attribute_row.id
                row.date_config = _date_config_with_ownership_ids(hierarchy, level_ids, attribute_ids)
                await _validate_hierarchy_levels(db, row, project_id=project_id)

            await db.commit()
        except HTTPException:
            await db.rollback()
            raise
        except Exception as exc:
            # Bug-6559: lazy import of IntegrityError to avoid import-time
            # coupling with sqlalchemy.exc under partial installs.
            from sqlalchemy.exc import IntegrityError

            if isinstance(exc, IntegrityError):
                await db.rollback()
                raise HTTPException(
                    status_code=409,
                    detail=f"Hierarchy import failed due to a constraint conflict: {exc.orig}",
                )
            raise

        return ModelImportResponse(
            imported_hierarchies=imported_hierarchies,
            imported_levels=imported_levels,
            warnings=warnings,
        )
