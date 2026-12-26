"""Authoring for explicit FactGroup membership over the ModelTable catalogue."""
from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from shared.db.models import ConformedDimension, FactGroup, FactGroupDimensionBinding, FactGroupTableBinding, ModelTable
from shared.db.session import get_tenant_db
from shared.schemas.pydantic_models import (
    FactGroupCreate,
    FactGroupResponse,
    FactGroupTableBindingCreate,
    FactGroupTableBindingResponse,
    FactGroupUpdate,
)
from shared.semantic.graph_order import is_fact_table
from shared.semantic.model_validator import revalidate_model
from src.api._model_lock import acquire_model_definition_lock
from src.api._scope import ensure_model_in_project, ensure_refs_in_model
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role
from src.dependencies.guard import (
    acknowledgement_required,
    assert_no_typed_program_references,
    typed_program_uses,
    confirm_impact_change,
    unresolved_composite_measures,
    unresolved_shared_calculations,
)


router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/fact-groups",
    tags=["fact-groups"],
)


async def _model_table_map(
    db, *, project_id: UUID, model_id: UUID, ids: set[UUID]
) -> dict[UUID, ModelTable]:
    if not ids:
        return {}
    rows = await ensure_refs_in_model(
        db,
        ModelTable,
        ref_ids=ids,
        model_id=model_id,
        project_id=project_id,
        field_name="table_bindings",
        noun="a model table",
    )
    return {row.id: row for row in rows}


async def _group_or_404(db, model_id: UUID, group_id: UUID) -> FactGroup:
    group = (
        await db.execute(
            select(FactGroup).where(
                FactGroup.id == group_id,
                FactGroup.model_id == model_id,
            )
        )
    ).scalar_one_or_none()
    if group is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="FactGroup not found",
        )
    return group


async def _response(
    db, group: FactGroup, *, project_id: UUID
) -> FactGroupResponse:
    bindings = (
        await db.execute(
            select(FactGroupTableBinding)
            .where(FactGroupTableBinding.fact_group_id == group.id)
            .order_by(FactGroupTableBinding.model_table_id, FactGroupTableBinding.id)
        )
    ).scalars().all()
    # Stored bindings predate the body-FK guard in some installations. Resolve
    # them through the same project/model predicate used on writes before
    # returning a response; a dangling or foreign binding is indistinguishable
    # from an unknown table and cannot disclose another model's row.
    await _model_table_map(
        db,
        project_id=project_id,
        model_id=group.model_id,
        ids={binding.model_table_id for binding in bindings},
    )
    return FactGroupResponse(
        id=group.id,
        model_id=group.model_id,
        name=group.name,
        slug=group.slug,
        table_bindings=[
            FactGroupTableBindingResponse.model_validate(binding)
            for binding in bindings
        ],
        created_at=group.created_at,
        updated_at=group.updated_at,
    )


# Bug-10532: only the name/slug unique constraints are a name clash.
_CLASH_DETAIL_BY_CONSTRAINT = {
    "uq_fact_groups_model_name": "A fact group with this name already exists in the model.",
    "uq_fact_groups_model_slug": "A fact group with this slug already exists in the model.",
}


def _integrity_conflict(exc: IntegrityError) -> HTTPException:
    """Report a failed fact-group write by the constraint that refused it."""
    message = str(getattr(exc, "orig", exc))
    for constraint, detail in _CLASH_DETAIL_BY_CONSTRAINT.items():
        if constraint in message:
            return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)
    # Any other constraint (e.g. a bound table removed meanwhile) is not a clash.
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            "The fact group could not be saved because its table bindings no "
            "longer match the model. Reload the model and try again."
        ),
    )


def _binding_ids(bindings: list[FactGroupTableBindingCreate]) -> set[UUID]:
    return {binding.model_table_id for binding in bindings}


async def _prepare_bindings(
    db,
    *,
    project_id: UUID,
    model_id: UUID,
    bindings: list[FactGroupTableBindingCreate],
) -> dict[UUID, ModelTable]:
    """Validate every body table FK against the path project and model.

    Returns the bound tables by id."""
    rows = await _model_table_map(
        db,
        project_id=project_id,
        model_id=model_id,
        ids=_binding_ids(bindings),
    )
    if len(rows) != len(bindings):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="One or more FactGroup table bindings could not be found.",
        )
    return rows


async def _replace_bindings(
    db,
    group_id: UUID,
    bindings: list[FactGroupTableBindingCreate],
) -> None:
    await db.execute(
        delete(FactGroupTableBinding).where(
            FactGroupTableBinding.fact_group_id == group_id
        )
    )
    for binding in bindings:
        db.add(
            FactGroupTableBinding(
                fact_group_id=group_id,
                model_table_id=binding.model_table_id,
            )
        )


async def validate_single_fact_group_membership(db, model_id: UUID) -> None:
    """Validate the final binding state under the model definition lock."""
    memberships = (await db.execute(
        select(ModelTable, FactGroup.name)
        .join(FactGroupTableBinding, FactGroupTableBinding.model_table_id == ModelTable.id)
        .join(FactGroup, FactGroup.id == FactGroupTableBinding.fact_group_id)
        .where(FactGroup.model_id == model_id, ModelTable.model_id == model_id)
        .order_by(FactGroup.name, FactGroup.id)
    )).all()
    groups_by_fact = {}
    for table, group_name in memberships:
        if not is_fact_table(table):
            continue
        previous_group = groups_by_fact.setdefault(table.id, group_name)
        if previous_group != group_name:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "FACT_TABLE_IN_MULTIPLE_GROUPS",
                    "message": (
                        f"Fact table {table.display_name or table.alias!r} belongs to "
                        f"both {previous_group!r} and {group_name!r}. "
                        "A fact table can belong to only one fact group."
                    ),
                },
            )


async def create_fact_group_rows(
    db, *, project_id: UUID, model_id: UUID, body: FactGroupCreate,
) -> FactGroup:
    """Add one FactGroup and its bindings without committing (caller holds the
    model lock). Shared by ``create_fact_group`` and the fact-group
    assistant's one-transaction apply (Bug-10504)."""
    bindings = list(body.table_bindings)
    await _prepare_bindings(
        db,
        project_id=project_id,
        model_id=model_id,
        bindings=bindings,
    )
    group = FactGroup(model_id=model_id, name=body.name, slug=body.slug)
    db.add(group)
    await db.flush()
    await _replace_bindings(db, group.id, bindings)
    await db.flush()
    return group


async def update_fact_group_rows(
    db, *, project_id: UUID, model_id: UUID, group_id: UUID, body: FactGroupUpdate,
    request: Request | None = None,
) -> FactGroup:
    """Apply one FactGroup update without committing (caller holds the lock).

    Shared by ``update_fact_group`` and the fact-group assistant's
    one-transaction apply (Bug-10504).

    Taking a lookup table out of a group that shared calculations or composite
    measures compute from is accepted once the caller has confirmed the
    warning (``acknowledged``): without it the answer is 409
    ``IMPACT_ACKNOWLEDGEMENT_REQUIRED`` naming the ones the removal leaves
    invalid, and the caller's transaction must not be committed.
    """
    group = await _group_or_404(db, model_id, group_id)
    current_bindings = (
        await db.execute(
            select(FactGroupTableBinding).where(
                FactGroupTableBinding.fact_group_id == group.id
            )
        )
    ).scalars().all()
    requested_bindings = body.table_bindings
    bindings = (
        list(requested_bindings)
        if requested_bindings is not None
        else [
            FactGroupTableBindingCreate(model_table_id=b.model_table_id)
            for b in current_bindings
        ]
    )
    tables = await _prepare_bindings(
        db,
        project_id=project_id,
        model_id=model_id,
        bindings=bindings,
    )
    current_ids = {binding.model_table_id for binding in current_bindings}
    requested_ids = _binding_ids(bindings)
    # A shared calculation that refers to this group is computed from the
    # group's fact rows, and its operands must stay inside the group's tables.
    # Adding or removing a fact table changes which rows the group stands for:
    # refused while anything computes from the group. Adding a table that is
    # not a fact table (a lookup or a calendar joined from the fact) changes
    # nothing. Taking such a table out can leave an operand outside the group:
    # accepted after the modeller confirms which composite measures and
    # shared calculations become invalid.
    removed_ids = current_ids - requested_ids
    removed_tables = (
        list((await db.execute(
            select(ModelTable).where(ModelTable.id.in_(removed_ids))
        )).scalars().all())
        if removed_ids else []
    )
    refused_while_referenced = any(
        is_fact_table(tables[table_id]) for table_id in requested_ids - current_ids
    ) or any(is_fact_table(table) for table in removed_tables)
    composites: list = []
    calculations: list = []
    broken_before: set[UUID] = set()
    calculations_broken_before: set[UUID] = set()
    if removed_ids and not refused_while_referenced:
        composites, calculations = await typed_program_uses(
            db, project_id=project_id, fact_group_ids=[group.id],
        )
        broken_before = await unresolved_composite_measures(db, composites)
        calculations_broken_before = await unresolved_shared_calculations(
            db, project_id, calculations
        )
    if refused_while_referenced:
        await assert_no_typed_program_references(
            db,
            project_id=project_id,
            model_id=model_id,
            fact_group_ids=[group.id],
            operation="change a FactGroup declaration",
        )
    updates = body.model_dump(exclude_unset=True)
    for field in ("name", "slug"):
        if field in updates:
            setattr(group, field, updates[field])
    if requested_bindings is not None:
        await _replace_bindings(db, group.id, bindings)
    await db.flush()
    if composites or calculations:
        broken = await unresolved_composite_measures(db, composites) - broken_before
        affected = [use for use in composites if use.measure_id in broken]
        calculations_broken = (
            await unresolved_shared_calculations(db, project_id, calculations)
            - calculations_broken_before
        )
        affected_calculations = [
            use for use in calculations if use.recipe_id in calculations_broken
        ]
        if affected or affected_calculations:
            confirm_impact_change(
                request,
                (str(project_id), str(model_id), "fact_group", str(group_id),
                 sorted(map(str, current_ids)), sorted(map(str, requested_ids))),
                _removal_warning(
                    group, removed_tables, affected, affected_calculations
                ),
                affected_measures=[
                    {
                        "measure_id": str(use.measure_id),
                        "measure_name": use.measure_name,
                        "model_id": str(use.model_id),
                        "model_name": use.model_name,
                    }
                    for use in affected
                ],
                affected_shared_calculations=[
                    {"id": str(use.recipe_id), "name": use.name}
                    for use in affected_calculations
                ],
            )
    return group


def _removal_warning(
    group: FactGroup, removed_tables: list, affected: list, affected_calculations: list
) -> str:
    """What taking these tables out of the group does, in the modeller's words."""
    tables = ", ".join(
        f"'{table.display_name or table.alias}'" for table in removed_tables
    )
    parts: list[str] = []
    if affected:
        measures = ", ".join(
            f"'{use.measure_name}' (model '{use.model_name}')" for use in affected
        )
        parts.append(f"these composite measures: {measures}")
    if affected_calculations:
        names = ", ".join(f"'{use.name}'" for use in affected_calculations)
        parts.append(f"these shared calculations: {names}")
    return (
        f"Taking {tables} out of fact group '{group.name}' leaves "
        f"{' and '.join(parts)} without a measure they are built from. "
        "Each of them will be marked invalid and listed in Model Health, and "
        "its model cannot be saved as a version or deployed until you add the "
        "table back to the fact group or change the calculation. Fields on "
        "the removed table become invalid as well."
    )


async def _revalidate_composite_homes(
    db, *, project_id: UUID, model_id: UUID, group_id: UUID,
) -> None:
    """Re-check the other models whose calculations compute from the group.

    A composite measure can live in another model of the project, and a
    shared calculation belongs to every model it computes from, so a change
    to this group's tables can make one invalid, or valid again. Each home
    model is re-checked in its own transaction, under its own lock.
    """
    composites, calculations = await typed_program_uses(
        db, project_id=project_id, fact_group_ids=[group_id],
    )
    homes = {use.model_id for use in composites} | {
        home for use in calculations for home in use.model_ids
    }
    for home_id in sorted(homes - {model_id}, key=str):
        await acquire_model_definition_lock(db, home_id)
        await revalidate_model(home_id, db, aggregates=False)
        await db.commit()


async def delete_fact_group_row(
    db, *, project_id: UUID, model_id: UUID, group_id: UUID,
    confirmed_binding_ids: list[UUID] | None = None,
) -> None:
    """Delete one FactGroup without committing (caller holds the model lock).
    Shared by ``delete_fact_group`` and the fact-group assistant (Bug-10504)."""
    group = await _group_or_404(db, model_id, group_id)
    await assert_no_typed_program_references(
        db,
        project_id=project_id,
        model_id=model_id,
        fact_group_ids=[group.id],
        operation="delete a FactGroup",
    )
    bindings = (await db.execute(
        select(FactGroupDimensionBinding.id, ConformedDimension.name)
        .join(ConformedDimension, ConformedDimension.id == FactGroupDimensionBinding.conformed_dimension_id)
        .where(
            FactGroupDimensionBinding.fact_group_id == group.id,
            FactGroupDimensionBinding.model_id == model_id,
            ConformedDimension.project_id == project_id,
        )
        .order_by(ConformedDimension.name, FactGroupDimensionBinding.id)
    )).all()
    if bindings and {binding.id for binding in bindings} != set(confirmed_binding_ids or ()):
        names = ", ".join(binding.name for binding in bindings)
        raise acknowledgement_required(
            f"Deleting {group.name!r} will remove its shared-dimension bindings: {names}.",
            fact_group_binding_ids=[str(binding.id) for binding in bindings],
        )
    await db.delete(group)
    await db.flush()


@router.post(
    "",
    response_model=FactGroupResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_fact_group(
    project_id: UUID,
    model_id: UUID,
    body: FactGroupCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> FactGroupResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        try:
            group = await create_fact_group_rows(
                db, project_id=project_id, model_id=model_id, body=body,
            )
            await validate_single_fact_group_membership(db, model_id)
            await revalidate_model(model_id, db, aggregates=False)
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise _integrity_conflict(exc) from exc
        await db.refresh(group)
        return await _response(db, group, project_id=project_id)


@router.get("", response_model=list[FactGroupResponse], dependencies=[require_role("viewer")])
async def list_fact_groups(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[FactGroupResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        groups = (
            await db.execute(
                select(FactGroup)
                .where(FactGroup.model_id == model_id)
                .order_by(FactGroup.name, FactGroup.id)
            )
        ).scalars().all()
        return [
            await _response(db, group, project_id=project_id) for group in groups
        ]


@router.get(
    "/{group_id}",
    response_model=FactGroupResponse,
    dependencies=[require_role("viewer")],
)
async def get_fact_group(
    project_id: UUID,
    model_id: UUID,
    group_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> FactGroupResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        return await _response(
            db,
            await _group_or_404(db, model_id, group_id),
            project_id=project_id,
        )


@router.patch(
    "/{group_id}",
    response_model=FactGroupResponse,
    dependencies=[require_role("modeler")],
)
async def update_fact_group(
    project_id: UUID,
    model_id: UUID,
    group_id: UUID,
    body: FactGroupUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
    request: Request = None,
) -> FactGroupResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        try:
            group = await update_fact_group_rows(
                db, project_id=project_id, model_id=model_id, group_id=group_id, body=body,
                request=request,
            )
            # The group's tables decide which fields are reachable, so the
            # model is re-checked with the change: fields and composite
            # measures become invalid, or valid again, at once.
            tables_changed = body.table_bindings is not None
            if tables_changed:
                await validate_single_fact_group_membership(db, model_id)
                await revalidate_model(model_id, db, aggregates=False)
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise _integrity_conflict(exc) from exc
        if tables_changed:
            await _revalidate_composite_homes(
                db, project_id=project_id, model_id=model_id, group_id=group.id,
            )
        await db.refresh(group)
        return await _response(db, group, project_id=project_id)


@router.delete(
    "/{group_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_fact_group(
    project_id: UUID,
    model_id: UUID,
    group_id: UUID,
    confirmed_binding_ids: Annotated[list[UUID] | None, Query()] = None,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        await delete_fact_group_row(
            db, project_id=project_id, model_id=model_id, group_id=group_id,
            confirmed_binding_ids=confirmed_binding_ids,
        )
        await revalidate_model(model_id, db, aggregates=False)
        await db.commit()
