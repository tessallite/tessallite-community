"""
Dimension CRUD routes.

Role requirements:
  GET (list / get) → viewer+
  POST / PATCH     → modeler+
  DELETE           → modeler+
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Literal

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError

from pydantic import BaseModel

from shared.auth.project_access import load_scoped_record
from src.api._source_types import TABLE_CONNECTOR, column_type, effective_column_type
from shared.aggregate_refresh_lock import acquire_refresh_lock
from shared.db.models import AggregateDefinition, Dimension, FactGroupDimensionBinding, HierarchyDefinition, HierarchyLevel, Measure, Model, ModelColumn, ModelTable, Persona, UserDefinedAttribute
from shared.db.session import get_tenant_db
from shared.schemas.pydantic_models import (
    DimensionCreate,
    DimensionResponse,
    DimensionUpdate,
    RedundantPartnerInfo,
)
from src.api._attribute_names import assert_attribute_names_available
from src.api._model_lock import acquire_model_definition_lock
from src.auth.middleware import CurrentUser, enforce_model_scope, get_current_user
from src.auth.rbac import require_role, role_can_author
from src.api._column_helpers import dimension_high_cardinality, resolve_column
from src.api._field_surface import (
    catalogue_snapshot, catalogue_surface, requested_query_scope, shared_field_rows,
)
from src.api._scope import (
    scoped_select,
    ensure_model_in_project,
    ensure_ref_in_model,
    glossary_text_for_target as _glossary_text_for_target,
    glossary_texts_for_targets as _glossary_texts_for_targets,
    purge_entity_soft_references,
)
from src.measure_rename import (
    UnsafeMeasureRename, propagate_measure_renames, saved_query_visibility_candidates,
)
from src.api.saved_queries import visible_saved_query_ids
from src.redundant_partners import load_redundant_partners as _load_redundant_partners

if TYPE_CHECKING:
    from src.dependencies.guard import DeleteImpactApproval

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/dimensions", tags=["dimensions"]
)

# Model-level router for cross-attribute operations (different prefix).
bulk_router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}", tags=["dimensions"]
)


async def _build_response(
    db,
    dim: Dimension,
    redundant_partners: dict | None = None,
    warnings: list[str] | None = None,
    glossary_texts: dict[UUID, str] | None = None,
    restricted_cols: set[UUID] | None = None,
    backing: tuple[ModelColumn | None, ModelTable | None] | None = None,
    *, project_id: UUID,
) -> DimensionResponse:
    """Build a DimensionResponse enriched with column name and table id.

    Cascades the source column's `is_hidden` flag onto the dimension itself
    so the gateway can filter the catalog without a second round trip
    (Phase 1 of the semantic-layer plan).

    Resolves `effective_description` from the glossary precedence chain
    `approved glossary entry > dimension.description > none` so the gateway
    can surface curated glossary text in Excel tooltips automatically
    (Phase 4 of the semantic-layer plan).

    Attaches a ``redundant_partner`` hint when the source column is on the
    dim side of an inner/left join to the fact table. The aggregate
    picker uses this to disable the entry and suggest the fact-side
    canonical column.
    """
    col_name = None
    col_data_type = None
    table_id = None
    table_alias = None
    table_display_name = None
    uda_name = None
    is_hidden = False
    high_cardinality: bool | None = None
    cardinality_estimate: int | None = None
    if dim.source_column_id:
        col = backing[0] if backing else await db.scalar(
            scoped_select(ModelColumn, model_id=dim.model_id, project_id=project_id)
            .where(ModelColumn.id == dim.source_column_id)
        )
        if col:
            col_name = col.column_name
            col_data_type = (
                effective_column_type(backing[1], col) if backing and backing[1] else await column_type(db, col)
            )
            table_id = col.model_table_id
            is_hidden = bool(col.is_hidden)
            cardinality_estimate = col.cardinality_estimate
    if dim.user_defined_attribute_id:
        uda = await load_scoped_record(db, UserDefinedAttribute, dim.user_defined_attribute_id, model_id=dim.model_id)
        if uda:
            uda_name = uda.name
            col_data_type = uda.output_data_type
            table_id = uda.table_id
    if table_id is not None:
        mt = backing[1] if backing and dim.source_column_id else await load_scoped_record(
            db, ModelTable, table_id, model_id=dim.model_id,
        )
        if mt:
            table_alias = mt.alias
            table_display_name = mt.display_name
            high_cardinality = dimension_high_cardinality(cardinality_estimate, mt.row_count_estimate)

    if glossary_texts is not None:
        glossary_text = glossary_texts.get(dim.id)
    else:
        # Bug-9392: no direct attachment falls back to the physical column's
        # term, matching the deployed snapshot (serialiser) exactly.
        glossary_text = await _glossary_text_for_target(
            db, dim.model_id, "dimension", dim.id,
            fallback_column_id=dim.source_column_id,
        )
    effective_description = glossary_text or dim.description

    partner_info = None
    if (
        redundant_partners is not None
        and dim.source_column_id is not None
        and dim.source_column_id in redundant_partners
    ):
        hint = redundant_partners[dim.source_column_id]
        # Bug-6141 (fail-closed): the redundant-partner hint echoes the partner
        # column's NAME (and a reason string built from it). If that partner
        # column is CLS-restricted for the effective persona, suppress the hint
        # entirely so a restricted column name does not leak on an otherwise
        # visible dimension.
        partner_restricted = (
            restricted_cols is not None
            and getattr(hint, "partner_column_id", None) in restricted_cols
        )
        if not partner_restricted:
            partner_info = RedundantPartnerInfo(
                partner_column_name=hint.partner_column_name,
                partner_table_name=hint.partner_table_name,
                partner_physical_table=hint.partner_physical_table,
                join_type=hint.join_type,
                reason=hint.reason,
            )

    return DimensionResponse(
        id=dim.id,
        model_id=dim.model_id,
        name=dim.name,
        display_name=dim.display_name,
        description=dim.description,
        effective_description=effective_description,
        display_folder=dim.display_folder,
        is_hidden=is_hidden,
        source_column_id=dim.source_column_id,
        source_column_name=col_name,
        data_type=col_data_type,
        source_table_id=table_id,
        source_table_alias=table_alias,
        source_table_display_name=table_display_name,
        user_defined_attribute_id=dim.user_defined_attribute_id,
        user_defined_attribute_name=uda_name,
        is_time_dim=dim.is_time_dim,
        time_grain=dim.time_grain,
        calc_expression=getattr(dim, "calc_expression", None),
        calc_expression_tables=getattr(dim, "calc_expression_tables", None),
        is_invalid=bool(getattr(dim, "is_invalid", False)),
        invalid_reason=getattr(dim, "invalid_reason", None),
        redundant_partner=partner_info,
        high_cardinality=high_cardinality,
        warnings=warnings or [],
        created_at=dim.created_at,
        updated_at=dim.updated_at,
    )




# F-018-20: `_glossary_text_for_target` was copy-pasted here and in measures.py.
# It now lives in `_scope.py` and is imported above (aliased to the same name).


@router.post(
    "",
    response_model=DimensionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_dimension(
    project_id: UUID,
    model_id: UUID,
    body: DimensionCreate,
    current_user: CurrentUser = Depends(get_current_user),
) -> DimensionResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        dim = await create_dimension_in_session(db, project_id, model_id, body, current_user)
        await db.commit()
        await db.refresh(dim)
        return await _build_response(db, dim, project_id=project_id)


def _refuse_direct_calc_expression(expression: str | None) -> None:
    if expression is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "calc_expression cannot be set directly. Create a validated "
                "user-defined attribute and set user_defined_attribute_id instead."
            ),
        )


async def create_dimension_in_session(db, project_id: UUID, model_id: UUID, body: DimensionCreate, current_user: CurrentUser) -> Dimension:
    """Apply in the caller's model-scoped transaction, with its definition lock held."""
    _refuse_direct_calc_expression(body.calc_expression)
    await assert_attribute_names_available(db, model_id, [body.name])
    if body.user_defined_attribute_id and (body.source_table_id or body.source_column_name):
        raise HTTPException(
            status_code=400,
            detail="Provide either source column fields or user_defined_attribute_id, not both",
        )
    source_column_id = None
    user_defined_attribute_id = body.user_defined_attribute_id
    if body.source_table_id and body.source_column_name:
        col = await resolve_column(
            db,
            body.source_table_id,
            body.source_column_name,
            body.data_type or "unknown",
            model_id=model_id,
            project_id=project_id,
        )
        source_column_id = col.id
    elif user_defined_attribute_id:
        await ensure_ref_in_model(
            db,
            UserDefinedAttribute,
            ref_id=user_defined_attribute_id,
            model_id=model_id,
            project_id=project_id,
            field_name="user_defined_attribute_id",
            noun="a user-defined attribute in this model",
            required=True,
        )

    # Bug-10640: a dimension made from a calculated field carries the
    # field's description unless the request gives its own, so it reaches
    # the agent's planner and the BI catalogues like any dimension's.
    description = body.description
    if description is None and user_defined_attribute_id:
        uda = await db.get(UserDefinedAttribute, user_defined_attribute_id)
        description = getattr(uda, "description", None)

    dim = Dimension(
        model_id=model_id,
        name=body.name,
        display_name=body.display_name or body.name,
        description=description,
        source_column_id=source_column_id,
        user_defined_attribute_id=user_defined_attribute_id,
        is_time_dim=body.is_time_dim,
        time_grain=body.time_grain,
    )
    db.add(dim)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        if "dimensions_model_id_name_key" in str(exc):
            raise HTTPException(
                status_code=409,
                detail=f"A dimension named '{body.name}' already exists in this model.",
            )
        raise
    return dim


_CONSUMER_DIMENSION_FIELDS = frozenset({
    "id", "model_id", "name", "display_name", "description", "effective_description",
    "display_folder", "is_hidden", "data_type", "is_time_dim", "time_grain",
    "is_backed_attribute", "is_calculated_attribute", "high_cardinality",
    "is_shared", "created_at", "updated_at",
})


def _published_dimension_response(row, catalogue, description, reader_role) -> DimensionResponse:
    from src.deployed_metadata import authoring_response, snapshot_response

    response = snapshot_response(DimensionResponse, row, catalogue, glossary_description=description)
    return authoring_response(
        response, can_author=role_can_author(reader_role), consumer_fields=_CONSUMER_DIMENSION_FIELDS,
    )


@router.get("", response_model=list[DimensionResponse])
async def list_dimensions(
    project_id: UUID,
    model_id: UUID,
    persona_id: UUID | None = Query(default=None),
    deployed_only: bool = Query(default=False),
    filter_dimension_ids: Annotated[list[UUID] | None, Query(alias="filter_dimension_id")] = None,
    include_hidden: bool = Query(default=False, deprecated=True),
    current_user: CurrentUser = Depends(get_current_user),
    reader_role: str | None = require_role("viewer"),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> list[DimensionResponse]:
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    if filter_dimension_ids and not (deployed_only and query_scope):
        raise HTTPException(status_code=422, detail="Filter fields require a deployed query scope")
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        surface = await catalogue_surface(
            db, current_user, project_id, model_id, persona_id=persona_id,
            deployed_only=deployed_only, query_scope=query_scope,
        )
        if surface is not None:
            from src.deployed_metadata import deployed_glossary_descriptions

            catalogue = await catalogue_snapshot(db, model_id, "dimensions", surface)
            field_ids = surface["dimensions"]
            if filter_dimension_ids:
                allowed_filters = set(surface.get("filter_dimensions", field_ids))
                field_ids = allowed_filters.intersection(map(str, filter_dimension_ids))
            rows = [
                catalogue.rows[field_id] for field_id in field_ids
                if field_id in catalogue.rows
            ]
            if deployed_only and not filter_dimension_ids:
                rows += [
                    {**field, "model_id": str(model_id), "is_shared": True}
                    for field in shared_field_rows(surface, catalogue.snapshot)
                ]
            descriptions = await deployed_glossary_descriptions(
                catalogue, model_id=model_id, family_name="dimensions",
                current_user=current_user, persona_id=persona_id, query_scope=query_scope,
            )
            return [
                _published_dimension_response(row, catalogue, descriptions.get(str(row["id"])), reader_role)
                for row in sorted(rows, key=lambda row: row["name"])
            ]
        stmt = (
            select(Dimension, ModelColumn, ModelTable)
            .outerjoin(ModelColumn, ModelColumn.id == Dimension.source_column_id)
            .outerjoin(ModelTable, and_(
                ModelTable.id == ModelColumn.model_table_id, ModelTable.model_id == model_id,
            ))
            .options(TABLE_CONNECTOR)
            .where(Dimension.model_id == model_id).order_by(Dimension.name)
        )
        partners = await _load_redundant_partners(db, model_id)
        result = await db.execute(stmt)
        rows = result.all()
        dims = [d for d, _, _ in rows]
        glossary_texts = await _glossary_texts_for_targets(
            db, model_id, "dimension", [d.id for d in dims],
            fallback_column_ids={d.id: d.source_column_id for d in dims},
        )
        responses = [
            await _build_response(
                db, d, partners, project_id=project_id, glossary_texts=glossary_texts,
                # A column whose table is outside the model is not shown.
                backing=(col if table else None, table),
            )
            for d, col, table in rows
        ]
        return responses


@router.get("/{dimension_id}", response_model=DimensionResponse)
async def get_dimension(
    project_id: UUID,
    model_id: UUID,
    dimension_id: UUID,
    persona_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
    reader_role: str | None = require_role("viewer"),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> DimensionResponse:
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        surface = await catalogue_surface(
            db, current_user, project_id, model_id, persona_id=persona_id, query_scope=query_scope,
        )
        if surface is not None:
            from src.deployed_metadata import deployed_glossary_descriptions

            catalogue = await catalogue_snapshot(db, model_id, "dimensions", surface)
            row = catalogue.rows.get(str(dimension_id))
            if row is None or str(dimension_id) not in surface["dimensions"]:
                raise HTTPException(status_code=404, detail="Dimension not found")
            descriptions = await deployed_glossary_descriptions(
                catalogue, model_id=model_id, family_name="dimensions",
                current_user=current_user, persona_id=persona_id, query_scope=query_scope,
            )
            return _published_dimension_response(row, catalogue, descriptions.get(str(dimension_id)), reader_role)
        row = (await db.execute(
            scoped_select(Dimension, model_id=model_id, project_id=project_id)
            .where(Dimension.id == dimension_id)
        )).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Dimension not found")
        partners = await _load_redundant_partners(db, model_id)
        return await _build_response(db, row, partners, project_id=project_id)


@router.patch(
    "/{dimension_id}",
    response_model=DimensionResponse,
    dependencies=[require_role("modeler")],
)
async def update_dimension(
    project_id: UUID,
    model_id: UUID,
    dimension_id: UUID,
    body: DimensionUpdate,
    current_user: CurrentUser = Depends(get_current_user),
) -> DimensionResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        d, rename_warnings = await update_dimension_in_session(db, project_id, model_id, dimension_id, body, current_user)
        await db.commit()
        await db.refresh(d)
        return await _build_response(db, d, project_id=project_id, warnings=rename_warnings)


async def update_dimension_in_session(db, project_id: UUID, model_id: UUID, dimension_id: UUID, body: DimensionUpdate, current_user: CurrentUser) -> tuple[Dimension, list[str]]:
    """Apply in the caller's model-scoped transaction, with its definition lock held."""
    _refuse_direct_calc_expression(body.calc_expression)
    d = (await db.execute(scoped_select(Dimension, model_id=model_id, project_id=project_id).where(Dimension.id == dimension_id))).scalar_one_or_none()
    if d is None:
        raise HTTPException(status_code=404, detail="Dimension not found")
    updates = body.model_dump(exclude_unset=True)
    old_name = d.name
    new_name = updates.get("name")
    if "name" in updates and not (new_name and new_name.strip()):
        raise HTTPException(status_code=422, detail="Dimension name must not be empty.")
    if new_name is not None and new_name != old_name:
        await _prepare_dimension_renames(db, model_id, {old_name: new_name})
        await assert_attribute_names_available(db, model_id, [new_name], dimension_ids={d.id})
    if "source_column_id" in updates:
        # Bug-10442: this field used to be dropped silently (200, no change).
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "source_column_id cannot be set directly. Remap the dimension "
                "with source_table_id and source_column_name. The dimension's "
                "hidden flag and data type follow the mapped column."
            ),
        )
    if "calc_expression" in updates:
        updates["calc_expression_tables"] = None
    previous_backing = (d.source_column_id, d.user_defined_attribute_id)
    source_column_id, uda_id = previous_backing
    if "user_defined_attribute_id" in updates and (
        "source_table_id" in updates or "source_column_name" in updates
    ):
        raise HTTPException(
            status_code=400,
            detail="Provide either source column fields or user_defined_attribute_id, not both",
        )
    # Resolve column name if provided
    if "source_table_id" in updates and "source_column_name" in updates:
        table_id = updates.pop("source_table_id")
        col_name = updates.pop("source_column_name")
        if table_id and col_name:
            col = await resolve_column(
                db, table_id, col_name,
                model_id=model_id, project_id=project_id,
            )
            source_column_id, uda_id = col.id, None
        else:
            source_column_id = None
    else:
        updates.pop("source_table_id", None)
        updates.pop("source_column_name", None)
    if "user_defined_attribute_id" in updates:
        uda_id = updates.pop("user_defined_attribute_id")
        if uda_id:
            await ensure_ref_in_model(
                db,
                UserDefinedAttribute,
                ref_id=uda_id,
                model_id=model_id,
                project_id=project_id,
                field_name="user_defined_attribute_id",
                noun="a user-defined attribute in this model",
                required=True,
            )
            source_column_id = None
    await set_dimension_backing(
        db, d, source_column_id=source_column_id, uda_id=uda_id,
    )
    if new_name and "display_name" not in updates and (not d.display_name or d.display_name == d.name):
        updates["display_name"] = new_name
    if "display_name" in updates and (updates["display_name"] is None or not str(updates["display_name"]).strip()):
        updates["display_name"] = new_name or d.name
    for k, v in updates.items():
        setattr(d, k, v)
    rename_warnings: list[str] = []
    if new_name and new_name != old_name and any(previous_backing):
        old_column_id, old_uda_id = previous_backing
        hlevel_result = await db.execute(
            select(HierarchyLevel.name, HierarchyDefinition.name)
            .join(HierarchyDefinition, HierarchyLevel.hierarchy_id == HierarchyDefinition.id)
            .where(HierarchyDefinition.model_id == model_id)
            .where(
                HierarchyLevel.key_attribute_id == (old_column_id or old_uda_id),
                HierarchyLevel.key_attribute_source == (
                    "physical_column" if old_column_id is not None else "user_defined_attribute"
                ),
            )
        )
        for lvl_name, hier_name in hlevel_result.all():
            rename_warnings.append(
                f"Hierarchy level '{lvl_name}' on hierarchy "
                f"'{hier_name}' keeps its name after the dimension rename"
            )
    # Recheck a submitted backing even when its identity stayed the same.
    # Resolving the source column can repair its registration.
    if {"source_table_id", "source_column_name", "user_defined_attribute_id"} & body.model_fields_set:
        from shared.semantic.model_validator import revalidate_model

        await db.flush()
        await revalidate_model(model_id, db, aggregates=False)
    await db.flush()
    return d, rename_warnings


async def set_dimension_backing(
    db, dimension: Dimension, *, source_column_id: UUID | None, uda_id: UUID | None,
) -> bool:
    """Change a backing field only after the modeller moves any shared bindings."""
    if (source_column_id, uda_id) == (dimension.source_column_id, dimension.user_defined_attribute_id):
        return False
    bound = (await db.execute(
        select(FactGroupDimensionBinding.id).where(
            FactGroupDimensionBinding.dimension_id == dimension.id,
            FactGroupDimensionBinding.model_id == dimension.model_id,
        ).limit(1)
    )).scalar_one_or_none()
    if bound is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Dimension '{dimension.name}' is used by a conformed binding. "
                "Update or remove that explicit binding before changing its backing field."
            ),
        )
    dimension.source_column_id, dimension.user_defined_attribute_id = source_column_id, uda_id
    return True


async def _assert_no_persona_filters(db, model_id: UUID, names: set[str]) -> None:
    """Protect filtered dimensions while the live persona still refers to them."""
    dimensions = {str(dim_id): name for dim_id, name in (await db.execute(
        select(Dimension.id, Dimension.name)
        .where(Dimension.model_id == model_id, Dimension.name.in_(names))
    )).all()}
    personas = (await db.execute(
        select(Persona.name, Persona.default_filters).where(Persona.model_id == model_id)
    )).all()
    for persona_name, filters in personas:
        affected = {dimensions[key] for key in filters.keys() & dimensions.keys()}
        if affected:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Cannot delete {', '.join(sorted(affected))}; "
                    f"persona '{persona_name}' uses a default filter on it. "
                    "Update that persona's default filters first."
                ),
            )


async def _dimension_aggregates(db, model_id: UUID, names: set[str]) -> list[AggregateDefinition]:
    aggregates = (await db.execute(
        select(AggregateDefinition).where(AggregateDefinition.model_id == model_id)
    )).scalars().all()
    return [agg for agg in aggregates if isinstance(agg.grain, list) and names.intersection(agg.grain)]


async def assert_dimensions_deletable(db, model_id: UUID, names: set[str]) -> None:
    """Protect dimensions removed by single deletes and by owning-object cascades."""
    if not names:
        return
    await _assert_no_persona_filters(db, model_id, names)
    aggregates = await _dimension_aggregates(db, model_id, names)
    if aggregates:
        affected = names.intersection(aggregates[0].grain)
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot delete {', '.join(sorted(affected))}; aggregate "
                f"'{aggregates[0].physical_table_name}' uses it in its grain. "
                "Remove the dependent aggregate first."
            ),
        )


async def _prepare_dimension_renames(db, model_id: UUID, renames: dict[str, str]) -> None:
    if not renames:
        return
    aggregate_updates: list[tuple[AggregateDefinition, list[str]]] = []
    for agg in await _dimension_aggregates(db, model_id, set(renames)):
        if not await acquire_refresh_lock(db, agg.id):
            raise HTTPException(
                status_code=409,
                detail=f"Aggregate '{agg.physical_table_name}' is refreshing. Retry the rename when it finishes.",
            )
        await db.refresh(agg, attribute_names=["grain", "status"])
        grain = [renames.get(name, name) for name in agg.grain]
        if grain != agg.grain:
            aggregate_updates.append((agg, grain))

    for agg, grain in aggregate_updates:
        # Physical grain still describes the existing artifact until rebuild.
        agg.grain = grain
        if agg.status == "fresh":
            agg.status = "pending"


@router.delete(
    "/{dimension_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_dimension(
    project_id: UUID,
    model_id: UUID,
    dimension_id: UUID,
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        await delete_dimension_in_session(db, project_id, model_id, dimension_id, request, current_user)
        await db.commit()


async def delete_dimension_in_session(
    db, project_id: UUID, model_id: UUID, dimension_id: UUID, request: Request, current_user: CurrentUser,
    *, impact_approval: DeleteImpactApproval | None = None,
) -> None:
    """Apply in the caller's model-scoped transaction, with its definition lock held."""
    from shared.semantic.model_validator import revalidate_model
    from src.api.personas import strip_id_from_personas

    d = (await db.execute(scoped_select(Dimension, model_id=model_id, project_id=project_id).where(Dimension.id == dimension_id))).scalar_one_or_none()
    if d is None:
        raise HTTPException(status_code=404, detail="Dimension not found")

    await assert_dimensions_deletable(db, model_id, {d.name})

    from src.dependencies.guard import assert_no_typed_program_references

    binding_rows = (
        await db.execute(
            select(
                FactGroupDimensionBinding.id,
                FactGroupDimensionBinding.conformed_dimension_id,
            ).where(
                FactGroupDimensionBinding.model_id == model_id,
                FactGroupDimensionBinding.dimension_id == dimension_id,
            )
        )
    ).all()
    await assert_no_typed_program_references(
        db,
        project_id=project_id,
        model_id=model_id,
        binding_ids=[row.id for row in binding_rows],
        conformed_dimension_ids=[
            row.conformed_dimension_id for row in binding_rows
        ],
        operation="delete a dimension used by a conformed binding",
    )

    # Bug-7787 Phase 3: impact guard — block or require acknowledgement
    # before proceeding with the delete.
    from src.dependencies.guard import evaluate_delete_impact

    await evaluate_delete_impact(
        db, current_user.tenant_id, project_id, model_id,
        "dimension", dimension_id, request=request, approval=impact_approval,
    )
    await strip_id_from_personas(
        db, actor_email=current_user.email, model_id=model_id, object_id=dimension_id, object_class="dimension"
    )
    # Bug-11005: a deleted dimension leaves the model's default
    # drill-through columns.
    owning_model = await db.get(Model, model_id)
    default_drill = getattr(owning_model, "default_drill_dimension_ids", None)
    if isinstance(default_drill, list) and str(dimension_id) in {
        str(value) for value in default_drill
    }:
        owning_model.default_drill_dimension_ids = [
            value for value in default_drill if str(value) != str(dimension_id)
        ] or None
    # Soft-referencing translation/preference rows have no FK back to the
    # dimension and would otherwise linger forever (F-029-15).
    await purge_entity_soft_references(db, model_id=model_id, entity_id=dimension_id)
    await db.delete(d)
    await db.flush()
    await revalidate_model(model_id, db, aggregates=False)


# ---------------------------------------------------------------------------
# Bulk rename — model-level endpoint, shared between dimensions and measures
# ---------------------------------------------------------------------------

def _auto_display_name(name: str) -> str:
    """Auto-generate display_name from a snake_case identifier."""
    return name.replace("_", " ").title()


class BulkRenameItem(BaseModel):
    # Any other value is refused rather than silently left unrenamed.
    type: Literal["dimension", "measure"]
    id: UUID
    name: str


class BulkRenameRequest(BaseModel):
    renames: list[BulkRenameItem]


class BulkRenameResult(BaseModel):
    renamed: int


@bulk_router.post(
    "/bulk-rename-attributes",
    response_model=BulkRenameResult,
    dependencies=[require_role("modeler")],
)
async def bulk_rename_attributes(
    project_id: UUID,
    model_id: UUID,
    body: BulkRenameRequest,
    current_user: CurrentUser = Depends(get_current_user),
) -> BulkRenameResult:
    """Atomically rename a batch of dimensions and/or measures.

    Validates model-wide uniqueness before committing.  Preserves
    display_name when it was manually customised (i.e. differs from
    the auto-generated prettification of the current name).
    """
    if not body.renames:
        return BulkRenameResult(renamed=0)

    # --- basic validation ---
    incoming_names = [r.name.strip() for r in body.renames]
    for n in incoming_names:
        if not n:
            raise HTTPException(status_code=422, detail="Rename name must not be empty.")
        if len(n) > 255:
            raise HTTPException(status_code=422, detail=f"Name too long: {n!r}")

    dim_ids = {r.id for r in body.renames if r.type == "dimension"}
    meas_ids = {r.id for r in body.renames if r.type == "measure"}

    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock

        await assert_attribute_names_available(
            db, model_id, incoming_names, dimension_ids=dim_ids, measure_ids=meas_ids,
        )

        # Apply renames.
        rename_map = {r.id: r.name.strip() for r in body.renames}
        renamed = 0

        measure_renames: dict[UUID, tuple[str, str]] = {}
        for meas_id in meas_ids:
            measure = await load_scoped_record(db, Measure, meas_id, model_id=model_id)
            if measure is None:
                raise HTTPException(
                    status_code=404, detail=f"Measure {meas_id} not found."
                )
            measure_renames[meas_id] = (measure.name, rename_map[meas_id])
        try:
            await propagate_measure_renames(db, model_id, measure_renames)
        except UnsafeMeasureRename as exc:
            await db.rollback()
            identity = current_user.email or current_user.user_id
            visible = await visible_saved_query_ids(
                db, model_id, current_user, saved_query_visibility_candidates(exc.references, identity),
            )
            raise HTTPException(
                status_code=409,
                detail=exc.detail_for(identity, visible_saved_queries=visible),
            ) from exc

        dimensions = []
        for dim_id in dim_ids:
            d = await load_scoped_record(db, Dimension, dim_id, model_id=model_id)
            if d is None:
                raise HTTPException(status_code=404, detail=f"Dimension {dim_id} not found.")
            dimensions.append(d)
        original_dim_names = {d.id: d.name for d in dimensions}
        dim_renames = {d.name: rename_map[d.id] for d in dimensions if d.name != rename_map[d.id]}
        await _prepare_dimension_renames(db, model_id, dim_renames)
        if dim_renames and {d.name.lower() for d in dimensions}.intersection(
            new_name.lower() for new_name in dim_renames.values()
        ):
            # Flush temporary names first so swaps/chains never trip the unique constraint mid-batch.
            for d in dimensions:
                if d.name != rename_map[d.id]:
                    d.name = f"__rename_{d.id.hex}"
            await db.flush()
        for d in dimensions:
            new_name = rename_map[d.id]
            old_name = original_dim_names[d.id]
            if _auto_display_name(old_name) == (d.display_name or ""):
                d.display_name = _auto_display_name(new_name)
            d.name = new_name
            renamed += 1

        measures_to_rename = []
        for meas_id in meas_ids:
            m = await load_scoped_record(db, Measure, meas_id, model_id=model_id)
            if m is None:
                raise HTTPException(status_code=404, detail=f"Measure {meas_id} not found.")
            measures_to_rename.append(m)
        if any(
            m.name != rename_map[m.id] and rename_map[m.id].lower() in {other.name.lower() for other in measures_to_rename}
            for m in measures_to_rename
        ):
            for m in measures_to_rename:
                if m.name != rename_map[m.id]:
                    m.name = f"__rename_{m.id.hex}"
            await db.flush()
        for m in measures_to_rename:
            new_name = rename_map[m.id]
            old_name = measure_renames[m.id][0]
            if _auto_display_name(old_name) == (m.display_name or ""):
                m.display_name = _auto_display_name(new_name)
            m.name = new_name
            renamed += 1

        try:
            await db.flush()
        except IntegrityError as exc:
            await db.rollback()
            if "model_id_name_key" in str(exc):
                raise HTTPException(
                    status_code=409,
                    detail="One or more names conflict with existing attributes.",
                )
            raise

        await db.commit()
        return BulkRenameResult(renamed=renamed)
