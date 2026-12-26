"""Authoring routes for explicit project conformed-dimension declarations."""
from __future__ import annotations

from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from shared.db.conformed_dimension_keys import peer_conformed_key_kinds
from shared.db.models import (
    ConformedDimension,
    Dimension,
    FactGroup,
    FactGroupDimensionBinding,
    Model,
)
from shared.db.session import get_tenant_db
from shared.schemas.pydantic_models import (
    ConformedDimensionCandidate,
    ConformedDimensionCandidates,
    ConformedDimensionCreate,
    ConformedDimensionResponse,
    ConformedDimensionUpdate,
    FactGroupDimensionBindingCreate,
    FactGroupDimensionBindingResponse,
    FactGroupDimensionBindingUpdate,
)
from src.api import _conformed_candidates as candidates_lib
from src.api._conformed_binding_options import binding_key_types
from src.api._model_lock import acquire_model_definition_lock
from src.api._scope import ensure_model_in_project, ensure_ref_in_model
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role
from src.api.table_preview import _extract_bearer, _introspect_via_router, _resolve_table_context
from src.dependencies.guard import assert_no_typed_program_references


router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/conformed-dimensions",
    tags=["dimensions"],
)


async def _identity_or_404(
    db,
    *,
    project_id: UUID,
    conformed_dimension_id: UUID,
    model_id: UUID | None = None,
) -> ConformedDimension:
    identity = (
        await db.execute(
            select(ConformedDimension).where(
                ConformedDimension.id == conformed_dimension_id,
                ConformedDimension.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if identity is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conformed dimension not found",
        )
    if model_id is not None:
        bound = (
            await db.execute(
                select(
                    select(FactGroupDimensionBinding.id)
                    .join(Model, Model.id == FactGroupDimensionBinding.model_id)
                    .where(
                        FactGroupDimensionBinding.conformed_dimension_id == identity.id,
                        FactGroupDimensionBinding.model_id == model_id,
                        Model.project_id == project_id,
                    ).exists()
                )
            )
        ).scalar_one()
        if not bound:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conformed dimension is not bound to this model",
            )
    return identity


async def _identity_participant_model_ids(
    db, *, project_id: UUID, identity_id: UUID, current_model_id: UUID
) -> set[UUID]:
    """Return only project-owned participants and fail closed on foreign rows."""
    identity = (
        await db.execute(
            select(ConformedDimension.id).where(
                ConformedDimension.id == identity_id,
                ConformedDimension.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if identity is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conformed dimension not found",
        )
    foreign = (
        await db.execute(
            select(FactGroupDimensionBinding.id)
            .join(Model, Model.id == FactGroupDimensionBinding.model_id)
            .where(
                FactGroupDimensionBinding.conformed_dimension_id == identity_id,
                Model.project_id != project_id,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if foreign is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Conformed dimension contains an invalid model binding.",
        )
    rows = (
        await db.execute(
            select(FactGroupDimensionBinding.model_id)
            .join(Model, Model.id == FactGroupDimensionBinding.model_id)
            .where(
                FactGroupDimensionBinding.conformed_dimension_id == identity_id,
                Model.project_id == project_id,
            )
        )
    ).scalars().all()
    return set(rows) | {current_model_id}


async def _revalidate_identity_participants(
    db,
    *,
    project_id: UUID,
    identity_id: UUID,
    current_model_id: UUID,
    expected_model_ids: set[UUID],
    require_current_binding: bool,
) -> ConformedDimension:
    # A declaration with no bindings has no common participant-model lock.
    # Serialize writes to that same identity before rechecking participants.
    await db.execute(
        select(ConformedDimension.id).where(
            ConformedDimension.id == identity_id,
            ConformedDimension.project_id == project_id,
        ).with_for_update()
    )
    actual = await _identity_participant_model_ids(
        db,
        project_id=project_id,
        identity_id=identity_id,
        current_model_id=current_model_id,
    )
    if actual != expected_model_ids:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The ConformedDimension participants changed concurrently; retry this edit.",
        )
    return await _identity_or_404(
        db,
        project_id=project_id,
        conformed_dimension_id=identity_id,
        model_id=current_model_id if require_current_binding else None,
    )


async def _validate_binding(
    db,
    *,
    project_id: UUID,
    model_id: UUID,
    body: FactGroupDimensionBindingCreate,
    options: dict[UUID, dict[UUID, str]] | None = None,
) -> str:
    """Prove the key belongs to the selected fact group and return its type."""
    await ensure_ref_in_model(
        db,
        FactGroup,
        ref_id=body.fact_group_id,
        model_id=model_id,
        project_id=project_id,
        field_name="bindings[].fact_group_id",
        required=True,
        noun="a FactGroup",
    )
    dimension = await ensure_ref_in_model(
        db,
        Dimension,
        ref_id=body.dimension_id,
        model_id=model_id,
        project_id=project_id,
        field_name="bindings[].dimension_id",
        required=True,
        noun="a model dimension",
    )

    if dimension.source_column_id is None:
        raise HTTPException(status_code=422, detail="A shared dimension requires a physical key column.")
    options = options if options is not None else await binding_key_types(db, model_id)
    kind = options.get(body.fact_group_id, {}).get(body.dimension_id)
    if kind is None:
        raise HTTPException(
            status_code=422,
            detail="Choose a dimension with a supported physical key in this fact group.",
        )
    return kind


async def _assert_compatible_keys(
    db, *, project_id: UUID, identity_id: UUID, kinds: set[str],
    replaced_ids: set[UUID] | None = None,
) -> None:
    if not kinds:
        return
    peers = await peer_conformed_key_kinds(
        db, project_id=project_id, identity_id=identity_id, replaced_ids=replaced_ids,
    )
    if len(kinds | peers) != 1 or None in peers:
        raise HTTPException(
            status_code=422,
            detail="Shared dimension bindings must use compatible key types across fact groups.",
        )


async def _refuse_name_clash(
    db, *, model_ids: set[UUID], name: str, identity_id: UUID | None
) -> None:
    """One model binds at most one shared dimension per name, so a bare name
    in that model's queries never needs its owner to resolve (Bug-13238)."""
    clash = (
        await db.execute(
            select(Model.slug)
            .join(FactGroupDimensionBinding, FactGroupDimensionBinding.model_id == Model.id)
            .join(
                ConformedDimension,
                ConformedDimension.id == FactGroupDimensionBinding.conformed_dimension_id,
            )
            .where(
                FactGroupDimensionBinding.model_id.in_(model_ids),
                ConformedDimension.name == name,
                *([ConformedDimension.id != identity_id] if identity_id else []),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if clash is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Model {clash!r} already uses a shared dimension named {name!r}. "
                "A model can use one shared dimension per name."
            ),
        )


def _binding_response(
    binding: FactGroupDimensionBinding,
    *,
    fact_group_name: str,
    dimension_name: str,
) -> FactGroupDimensionBindingResponse:
    return FactGroupDimensionBindingResponse(
        id=binding.id,
        model_id=binding.model_id,
        fact_group_id=binding.fact_group_id,
        fact_group_name=fact_group_name,
        dimension_id=binding.dimension_id,
        dimension_name=dimension_name,
        conformed_dimension_id=binding.conformed_dimension_id,
        created_at=binding.created_at,
        updated_at=binding.updated_at,
    )


async def _response(
    db, identity: ConformedDimension, *, model_id: UUID
) -> ConformedDimensionResponse:
    direct = (
        await db.execute(
            select(FactGroupDimensionBinding)
            .where(
                FactGroupDimensionBinding.conformed_dimension_id == identity.id,
                FactGroupDimensionBinding.model_id == model_id,
            )
            .order_by(FactGroupDimensionBinding.fact_group_id, FactGroupDimensionBinding.id)
        )
    ).scalars().all()
    scoped = (
        await db.execute(
            select(
                FactGroupDimensionBinding,
                FactGroup.name,
                Dimension.display_name,
                Dimension.name,
            )
            .join(
                FactGroup,
                (FactGroup.id == FactGroupDimensionBinding.fact_group_id)
                & (FactGroup.model_id == model_id),
            )
            .join(
                Dimension,
                (Dimension.id == FactGroupDimensionBinding.dimension_id)
                & (Dimension.model_id == model_id),
            )
            .where(
                FactGroupDimensionBinding.conformed_dimension_id == identity.id,
                FactGroupDimensionBinding.model_id == model_id,
            )
            .order_by(FactGroupDimensionBinding.fact_group_id, FactGroupDimensionBinding.id)
        )
    ).all()
    if len(scoped) != len(direct):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Conformed dimension contains an invalid stored binding.",
        )
    responses = [
        _binding_response(
            binding,
            fact_group_name=group_name,
            dimension_name=dimension_display_name or dimension_name,
        )
        for binding, group_name, dimension_display_name, dimension_name in scoped
    ]
    owner_slug = None
    if identity.owner_model_id is not None:
        owner_slug = (
            await db.execute(select(Model.slug).where(Model.id == identity.owner_model_id))
        ).scalar_one_or_none()
    return ConformedDimensionResponse(
        id=identity.id,
        project_id=identity.project_id,
        owner_model_id=identity.owner_model_id,
        owner_model_slug=owner_slug,
        name=identity.name,
        display_name=identity.display_name,
        bindings=responses,
        created_at=identity.created_at,
        updated_at=identity.updated_at,
    )


async def _create_binding(
    db,
    *,
    project_id: UUID,
    model_id: UUID,
    identity_id: UUID,
    body: FactGroupDimensionBindingCreate,
    options: dict[UUID, dict[UUID, str]] | None = None,
) -> FactGroupDimensionBinding:
    kind = await _validate_binding(
        db,
        project_id=project_id,
        model_id=model_id,
        body=body, options=options,
    )
    await _assert_compatible_keys(db, project_id=project_id, identity_id=identity_id, kinds={kind})
    binding = FactGroupDimensionBinding(
        model_id=model_id,
        fact_group_id=body.fact_group_id,
        dimension_id=body.dimension_id,
        conformed_dimension_id=identity_id,
    )
    db.add(binding)
    return binding


@router.get("", response_model=list[ConformedDimensionResponse], dependencies=[require_role("viewer")])
async def list_conformed_dimensions(
    project_id: UUID,
    model_id: UUID,
    include_project: bool = Query(
        default=False,
        description="Also list the project's shared dimensions bound only in other models "
        "(returned with no bindings for this model), so they can be mapped here.",
    ),
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[ConformedDimensionResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-10481: the project listing also shows identities with no binding
        # left (a model delete keeps project identities), so they stay visible
        # and can be mapped again instead of blocking their name forever.
        query = (
            select(ConformedDimension)
            .join(
                FactGroupDimensionBinding,
                FactGroupDimensionBinding.conformed_dimension_id == ConformedDimension.id,
                isouter=include_project,
            )
            .where(ConformedDimension.project_id == project_id)
            .distinct()
            .order_by(ConformedDimension.name, ConformedDimension.id)
        )
        if not include_project:
            query = query.where(FactGroupDimensionBinding.model_id == model_id)
        identities = (await db.execute(query)).scalars().all()
        return [await _response(db, identity, model_id=model_id) for identity in identities]


@router.post(
    "",
    response_model=ConformedDimensionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_conformed_dimension(
    project_id: UUID,
    model_id: UUID,
    body: ConformedDimensionCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ConformedDimensionResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        await _refuse_name_clash(db, model_ids={model_id}, name=body.name, identity_id=None)
        identity = ConformedDimension(
            project_id=project_id,
            owner_model_id=model_id,
            name=body.name,
            display_name=body.display_name or body.name,
        )
        db.add(identity)
        try:
            await db.flush()
            options = await binding_key_types(db, model_id) if body.bindings else {}
            for binding in body.bindings:
                await _create_binding(
                    db,
                    project_id=project_id,
                    model_id=model_id,
                    identity_id=identity.id,
                    body=binding, options=options,
                )
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            if "uq_fact_group_dimension_binding_identity_group" in str(exc):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This FactGroup is already bound to the ConformedDimension.",
                ) from exc
            if "uq_conformed_dimensions_project_owner_name" in str(exc):
                # Bug-10481/13238: this model already owns a shared dimension of
                # that name (possibly one no model binds any more); map it instead.
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"This model already owns a shared dimension named {body.name!r}. "
                        "Map it to this model instead of creating a new one."
                    ),
                ) from exc
            raise
        await db.refresh(identity)
        return await _response(db, identity, model_id=model_id)


@router.get("/binding-options", dependencies=[require_role("modeler")])
async def conformed_binding_options(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> dict[UUID, list[UUID]]:
    """Dimension ids the model can bind in each fact group."""
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        return {
            group: sorted(keys)
            for group, keys in (await binding_key_types(db, model_id)).items()
        }
    raise HTTPException(status_code=500, detail="tenant database session unavailable")


@router.get(
    "/{conformed_dimension_id}",
    response_model=ConformedDimensionResponse,
    dependencies=[require_role("viewer")],
)
async def get_conformed_dimension(
    project_id: UUID,
    model_id: UUID,
    conformed_dimension_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ConformedDimensionResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        identity = await _identity_or_404(
            db,
            project_id=project_id,
            conformed_dimension_id=conformed_dimension_id,
            model_id=model_id,
        )
        return await _response(db, identity, model_id=model_id)


@router.patch(
    "/{conformed_dimension_id}",
    response_model=ConformedDimensionResponse,
    dependencies=[require_role("modeler")],
)
async def update_conformed_dimension(
    project_id: UUID,
    model_id: UUID,
    conformed_dimension_id: UUID,
    body: ConformedDimensionUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ConformedDimensionResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        participant_ids = await _identity_participant_model_ids(
            db,
            project_id=project_id,
            identity_id=conformed_dimension_id,
            current_model_id=model_id,
        )
        await acquire_model_definition_lock(db, model_id, model_ids=participant_ids)
        identity = await _revalidate_identity_participants(
            db,
            project_id=project_id,
            identity_id=conformed_dimension_id,
            current_model_id=model_id,
            expected_model_ids=participant_ids,
            require_current_binding=True,
        )
        updates = body.model_dump(exclude_unset=True)
        payloads = updates.pop("bindings", None)
        if updates.get("name") not in (None, identity.name):
            await _refuse_name_clash(
                db, model_ids=participant_ids, name=updates["name"], identity_id=identity.id,
            )
        if payloads is not None:
            old = (
                await db.execute(
                    select(FactGroupDimensionBinding)
                    .where(
                        FactGroupDimensionBinding.conformed_dimension_id == identity.id,
                        FactGroupDimensionBinding.model_id == model_id,
                    )
                    .order_by(FactGroupDimensionBinding.fact_group_id, FactGroupDimensionBinding.id)
                )
            ).scalars().all()
            old_by_group = {binding.fact_group_id: binding for binding in old}
            prepared: list[FactGroupDimensionBindingCreate] = []
            seen_groups: set[UUID] = set()
            kinds: set[str] = set()
            options = await binding_key_types(db, model_id) if payloads else {}
            for raw in payloads:
                payload = (
                    raw
                    if isinstance(raw, FactGroupDimensionBindingCreate)
                    else FactGroupDimensionBindingCreate.model_validate(raw)
                )
                if payload.fact_group_id in seen_groups:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail="A ConformedDimension accepts one binding per FactGroup.",
                    )
                seen_groups.add(payload.fact_group_id)
                kinds.add(await _validate_binding(
                    db, project_id=project_id, model_id=model_id,
                    body=payload, options=options,
                ))
                prepared.append(payload)
            await _assert_compatible_keys(
                db, project_id=project_id, identity_id=identity.id, kinds=kinds,
                replaced_ids={binding.id for binding in old},
            )
            changed = {
                binding.id
                for binding in old
                if binding.fact_group_id not in seen_groups
                or binding.dimension_id
                != next(
                    (
                        payload.dimension_id
                        for payload in prepared
                        if payload.fact_group_id == binding.fact_group_id
                    ),
                    binding.dimension_id,
                )
            }
            if changed:
                await assert_no_typed_program_references(
                    db,
                    project_id=project_id,
                    model_id=model_id,
                    binding_ids=changed,
                    operation="change a conformed-dimension binding",
                )
            for binding in old:
                if binding.fact_group_id not in seen_groups:
                    await db.delete(binding)
            for payload in prepared:
                existing = old_by_group.get(payload.fact_group_id)
                if existing is None:
                    existing = FactGroupDimensionBinding(
                        model_id=model_id,
                        fact_group_id=payload.fact_group_id,
                        conformed_dimension_id=identity.id,
                    )
                    db.add(existing)
                existing.dimension_id = payload.dimension_id
        for field, value in updates.items():
            setattr(identity, field, value)
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            if "uq_fact_group_dimension_binding_identity_group" in str(exc):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This FactGroup is already bound to the ConformedDimension.",
                ) from exc
            if "uq_conformed_dimensions_project_owner_name" in str(exc) or (
                "uq_conformed_dimensions_project_name_ownerless" in str(exc)
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Its owner already has a shared dimension named {updates['name']!r}.",
                ) from exc
            raise
        await db.refresh(identity)
        return await _response(db, identity, model_id=model_id)


@router.delete(
    "/{conformed_dimension_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_conformed_dimension(
    project_id: UUID,
    model_id: UUID,
    conformed_dimension_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        participant_ids = await _identity_participant_model_ids(
            db,
            project_id=project_id,
            identity_id=conformed_dimension_id,
            current_model_id=model_id,
        )
        await acquire_model_definition_lock(db, model_id, model_ids=participant_ids)
        identity = await _revalidate_identity_participants(
            db,
            project_id=project_id,
            identity_id=conformed_dimension_id,
            current_model_id=model_id,
            expected_model_ids=participant_ids,
            require_current_binding=True,
        )
        binding_ids = (
            await db.execute(
                select(FactGroupDimensionBinding.id).where(
                    FactGroupDimensionBinding.conformed_dimension_id == identity.id,
                    FactGroupDimensionBinding.model_id == model_id,
                )
            )
        ).scalars().all()
        await assert_no_typed_program_references(
            db,
            project_id=project_id,
            model_id=model_id,
            binding_ids=binding_ids,
            conformed_dimension_ids=[identity.id],
            operation="delete a conformed dimension",
        )
        await db.execute(
            delete(FactGroupDimensionBinding).where(
                FactGroupDimensionBinding.conformed_dimension_id == identity.id,
                FactGroupDimensionBinding.model_id == model_id,
            )
        )
        remaining = (
            await db.execute(
                select(select(FactGroupDimensionBinding.id).where(
                    FactGroupDimensionBinding.conformed_dimension_id == identity.id
                ).exists())
            )
        ).scalar_one()
        if not remaining:
            await db.delete(identity)
        await db.commit()


@router.post(
    "/{conformed_dimension_id}/bindings",
    response_model=ConformedDimensionResponse,
    dependencies=[require_role("modeler")],
)
async def add_conformed_dimension_binding(
    project_id: UUID,
    model_id: UUID,
    conformed_dimension_id: UUID,
    body: FactGroupDimensionBindingCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ConformedDimensionResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        participant_ids = await _identity_participant_model_ids(
            db,
            project_id=project_id,
            identity_id=conformed_dimension_id,
            current_model_id=model_id,
        )
        await acquire_model_definition_lock(db, model_id, model_ids=participant_ids)
        identity = await _revalidate_identity_participants(
            db,
            project_id=project_id,
            identity_id=conformed_dimension_id,
            current_model_id=model_id,
            expected_model_ids=participant_ids,
            require_current_binding=False,
        )
        await _refuse_name_clash(
            db, model_ids={model_id}, name=identity.name, identity_id=identity.id,
        )
        await _create_binding(
            db,
            project_id=project_id,
            model_id=model_id,
            identity_id=identity.id,
            body=body,
        )
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            if "uq_fact_group_dimension_binding_identity_group" in str(exc):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This FactGroup is already bound to the ConformedDimension.",
                ) from exc
            raise
        await db.refresh(identity)
        return await _response(db, identity, model_id=model_id)


@router.patch(
    "/{conformed_dimension_id}/bindings/{binding_id}",
    response_model=ConformedDimensionResponse,
    dependencies=[require_role("modeler")],
)
async def update_conformed_dimension_binding(
    project_id: UUID,
    model_id: UUID,
    conformed_dimension_id: UUID,
    binding_id: UUID,
    body: FactGroupDimensionBindingUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ConformedDimensionResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        participant_ids = await _identity_participant_model_ids(
            db,
            project_id=project_id,
            identity_id=conformed_dimension_id,
            current_model_id=model_id,
        )
        await acquire_model_definition_lock(db, model_id, model_ids=participant_ids)
        identity = await _revalidate_identity_participants(
            db,
            project_id=project_id,
            identity_id=conformed_dimension_id,
            current_model_id=model_id,
            expected_model_ids=participant_ids,
            require_current_binding=True,
        )
        binding = (
            await db.execute(
                select(FactGroupDimensionBinding).where(
                    FactGroupDimensionBinding.id == binding_id,
                    FactGroupDimensionBinding.conformed_dimension_id == identity.id,
                    FactGroupDimensionBinding.model_id == model_id,
                )
            )
        ).scalar_one_or_none()
        if binding is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conformed dimension binding not found",
            )
        current = FactGroupDimensionBindingCreate(
            fact_group_id=(
                body.fact_group_id
                if body.fact_group_id is not None
                else binding.fact_group_id
            ),
            dimension_id=(
                body.dimension_id
                if body.dimension_id is not None
                else binding.dimension_id
            ),
        )
        kind = await _validate_binding(db, project_id=project_id, model_id=model_id, body=current)
        await _assert_compatible_keys(
            db, project_id=project_id, identity_id=identity.id, kinds={kind},
            replaced_ids={binding.id},
        )
        if (
            binding.fact_group_id != current.fact_group_id
            or binding.dimension_id != current.dimension_id
        ):
            await assert_no_typed_program_references(
                db,
                project_id=project_id,
                model_id=model_id,
                binding_ids=[binding.id],
                operation="change a conformed-dimension binding",
            )
        binding.fact_group_id = current.fact_group_id
        binding.dimension_id = current.dimension_id
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            if "uq_fact_group_dimension_binding_identity_group" in str(exc):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This FactGroup is already bound to the ConformedDimension.",
                ) from exc
            raise
        await db.refresh(identity)
        return await _response(db, identity, model_id=model_id)


@router.delete(
    "/{conformed_dimension_id}/bindings/{binding_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_conformed_dimension_binding(
    project_id: UUID,
    model_id: UUID,
    conformed_dimension_id: UUID,
    binding_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        participant_ids = await _identity_participant_model_ids(
            db,
            project_id=project_id,
            identity_id=conformed_dimension_id,
            current_model_id=model_id,
        )
        await acquire_model_definition_lock(db, model_id, model_ids=participant_ids)
        identity = await _revalidate_identity_participants(
            db,
            project_id=project_id,
            identity_id=conformed_dimension_id,
            current_model_id=model_id,
            expected_model_ids=participant_ids,
            require_current_binding=True,
        )
        binding = (
            await db.execute(
                select(FactGroupDimensionBinding).where(
                    FactGroupDimensionBinding.id == binding_id,
                    FactGroupDimensionBinding.conformed_dimension_id == identity.id,
                    FactGroupDimensionBinding.model_id == model_id,
                )
            )
        ).scalar_one_or_none()
        if binding is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conformed dimension binding not found",
            )
        await assert_no_typed_program_references(
            db,
            project_id=project_id,
            model_id=model_id,
            binding_ids=[binding.id],
            operation="delete a conformed-dimension binding",
        )
        await db.delete(binding)
        remaining = (
            await db.execute(
                select(select(FactGroupDimensionBinding.id).where(
                    FactGroupDimensionBinding.conformed_dimension_id == identity.id
                ).exists())
            )
        ).scalar_one()
        if not remaining:
            await db.delete(identity)
        await db.commit()


@router.get(
    "/{conformed_dimension_id}/candidates",
    response_model=ConformedDimensionCandidates,
    # Samples physical key values through /introspect: a modelling surface.
    dependencies=[require_role("modeler")],
)
async def conformed_dimension_candidates(
    request: Request,
    project_id: UUID,
    model_id: UUID,
    conformed_dimension_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ConformedDimensionCandidates:
    """Rank this model's dimensions for mapping to a shared dimension bound elsewhere."""
    bearer = _extract_bearer(request)
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        identity = await _identity_or_404(
            db, project_id=project_id, conformed_dimension_id=conformed_dimension_id,
        )
        reference_binding = (
            await db.execute(
                select(FactGroupDimensionBinding)
                .where(
                    FactGroupDimensionBinding.conformed_dimension_id == identity.id,
                    FactGroupDimensionBinding.model_id != model_id,
                )
                .order_by(FactGroupDimensionBinding.created_at, FactGroupDimensionBinding.id)
                .limit(1)
            )
        ).scalar_one_or_none()
        if reference_binding is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="This shared dimension is not bound in another model yet; "
                "bind it in the model that owns it first.",
            )
        references = await candidates_lib.key_columns(
            db, reference_binding.model_id, {reference_binding.dimension_id},
        )
        if not references:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="The shared dimension's reference binding has no physical key column.",
            )
        reference = references[0]

        async def probe_context(key):
            connector, _source, physical_name, error = await _resolve_table_context(
                db, key.table_id, expected_project_id=project_id,
            )
            return (connector, physical_name) if connector and not error else None

        async def sample(owner_model_id: UUID, key, context) -> list:
            connector, physical_name = context
            sql = candidates_lib.distinct_values_sql(connector, physical_name, key.column_name)
            rows, _columns = await _introspect_via_router(
                str(owner_model_id), sql, bearer, source_id=str(key.source_id),
            )
            values = [value for row in rows for value in row.values() if value is not None]
            if len(values) > candidates_lib.sample_limit():
                raise ValueError("Candidate sample exceeded the configured limit")
            return values

        async def count_matches(owner_model_id: UUID, key, context, values: list, value_type: str) -> int:
            if not values:
                return 0
            connector, physical_name = context
            sql = candidates_lib.membership_count_sql(
                connector, physical_name, key.column_name, values, value_type,
            )
            rows, _columns = await _introspect_via_router(
                str(owner_model_id), sql, bearer, source_id=str(key.source_id),
            )
            (matched_value,) = rows[0].values()
            matched = int(matched_value)
            if not 0 <= matched <= len(values):
                raise ValueError("Invalid membership count")
            return matched

        probe_errors = (HTTPException, httpx.RequestError, ValueError, IndexError, TypeError)
        reference_values = []
        try:
            reference_context = await probe_context(reference)
        except probe_errors:
            reference_context = None
        options = await binding_key_types(db, model_id)
        eligible_dimension_ids = {dimension_id for keys in options.values() for dimension_id in keys}
        assessed = [
            candidates_lib.assess(reference, key)
            for key in await candidates_lib.key_columns(db, model_id, eligible_dimension_ids)
        ]
        matching = [candidate for candidate in assessed if candidate.type_match]
        if matching and reference_context is not None:
            try:
                reference_values = await sample(reference_binding.model_id, reference, reference_context)
            except probe_errors:
                reference_context = None
        limit = candidates_lib.measured_candidate_limit()
        for index, candidate in enumerate(sorted(matching, key=candidates_lib.measurement_priority)):
            if reference_context is None:
                candidate.notes.append("reference_unmeasured")
                continue
            if index >= limit:
                candidate.notes.append("not_measured")
                continue
            try:
                context = await probe_context(candidate.key)
                if context is None:
                    candidate.notes.append("unmeasured")
                    continue
                values = await sample(model_id, candidate.key, context)
                matched = await count_matches(
                    reference_binding.model_id, reference, reference_context, values, candidate.key.data_type,
                )
                matched += await count_matches(
                    model_id, candidate.key, context, reference_values, reference.data_type,
                )
            except probe_errors:
                candidate.notes.append("unmeasured")
                continue
            candidates_lib.measure_overlap(
                candidate, matched, len(values) + len(reference_values),
                bounded_sample=max(len(values), len(reference_values)) >= candidates_lib.sample_limit(),
            )
        ranked = candidates_lib.rank(reference, assessed)
        return ConformedDimensionCandidates(
            conformed_dimension_id=identity.id,
            reference_model_id=reference_binding.model_id,
            reference_dimension_id=reference.dimension_id,
            reference_dimension_name=reference.dimension_name,
            reference_column_name=reference.column_name,
            candidates=[
                ConformedDimensionCandidate(
                    dimension_id=c.key.dimension_id,
                    dimension_name=c.key.dimension_name,
                    column_name=c.key.column_name,
                    data_type=c.key.data_type,
                    type_match=c.type_match,
                    level_match=c.level_match,
                    overlap=c.overlap,
                    matched_values=c.matched_values,
                    sampled_values=c.sampled_values,
                    name_hint=c.name_hint,
                    notes=c.notes,
                )
                for c in ranked
            ],
        )
    raise HTTPException(status_code=500, detail="tenant database session unavailable")
