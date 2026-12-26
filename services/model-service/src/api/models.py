"""
Model CRUD routes.

Role requirements:
  GET (list / get)  → viewer+
  POST              → modeler+
  PATCH             → modeler+
  DELETE            → modeler+
"""
from __future__ import annotations

import logging
import secrets
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import func, select

from shared.audit.logger import audit, audit_required
from shared.auth.middleware import has_privileged_platform_role
from shared.config.resolver import get_setting
from shared.webhooks.dispatcher import emit_webhook_logged as emit_webhook
from shared.db.models import (
    AggregateDefinition,
    DataSource,
    DataTarget,
    Dimension,
    Model,
    ModelVersion,
    ProjectConnection,
)
from src.api._cascade_delete import (
    delete_model_cascade, finish_delete, is_retryable_delete_conflict, models_reading_sources_of,
)
from src.api._canvas_layout import apply_canvas_layout_changes
from src.api._model_lock import acquire_model_definition_lock
from shared.db.model_draft_revision import MODEL_REVISION_HEADER, record_draft_change
from src.api._new_slug import refuse_ambiguous_slug
from src.api._scope import ensure_ref_in_model, ensure_refs_in_model
from shared.db.session import get_tenant_db
from shared.physical_cleanup import (
    delete_cleanup_detail, manual_cleanup_aggregates,
)
from shared.schemas.pydantic_models import ModelCreate, ModelResponse, ModelUpdate
from src.auth.middleware import CurrentUser, enforce_model_scope, get_current_user
from src.auth.rbac import caller_has_role, require_role, resolve_listable_model_scope
from src.api.measures import _dependent_measure_models
from src.api.personas import seed_technical_persona
from src.licensing_guard import enforce_create_cap
from src.api.git_settings import GitNotConfigured, git_target
from src.auth.middleware import enforce_embed_project_scope as _enforce_embed_project_scope
from src.api._scope import ensure_model_in_project

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects/{project_id}/models", tags=["models"])




async def _build_trust_meta(db, model: Model) -> dict:
    """Phase 5 of the semantic-layer plan: assemble the freshness / source /
    owner trust signals the gateway uses to render Excel column tooltips
    and synthetic info measures.

    `last_refreshed_at` is the most recent aggregate refresh timestamp on
    the model, falling back to the model's own updated_at if there are no
    aggregates yet. `source_system` is the connection type of the model's
    first DataSource. `owner` is the email/identity of whoever last saved
    (versioned) the model definition — the closest available approximation
    of responsible ownership until a dedicated owner column is added.
    """
    last_refreshed = None
    agg_result = await db.execute(
        select(AggregateDefinition.last_refreshed_at)
        .where(AggregateDefinition.model_id == model.id)
        .where(AggregateDefinition.last_refreshed_at.is_not(None))
        .order_by(AggregateDefinition.last_refreshed_at.desc())
        .limit(1)
    )
    last_refreshed_row = agg_result.scalar_one_or_none()
    if last_refreshed_row is not None:
        last_refreshed = last_refreshed_row.isoformat()
    else:
        last_refreshed = model.updated_at.isoformat() if model.updated_at else None

    source_system: str | None = None
    src_result = await db.execute(
        select(DataSource).where(DataSource.model_id == model.id).limit(1)
    )
    src = src_result.scalar_one_or_none()
    if src is not None:
        conn = await db.get(ProjectConnection, src.project_connection_id)
        source_system = conn.connection_type if conn else src.source_type

    # Bug-9872: populate owner from the most recent model version's author
    # instead of leaving it blank. ModelVersion.created_by records who saved
    # each version; the latest saver is the best available proxy for owner.
    owner = ""
    owner_result = await db.execute(
        select(ModelVersion.created_by)
        .where(ModelVersion.model_id == model.id)
        .order_by(ModelVersion.version_number.desc())
        .limit(1)
    )
    owner_row = owner_result.scalar_one_or_none()
    if owner_row:
        owner = str(owner_row)

    return {
        "last_refreshed_at": last_refreshed,
        "source_system": source_system,
        "owner": owner,
        # Bug-9023: the model's data-freshness date (last successful refresh).
        "data_refreshed_at": _iso(model.data_refreshed_at),
    }


def _iso(ts) -> str | None:
    return ts.isoformat() if ts is not None else None


def _attach_trust(meta: dict, response: ModelResponse) -> ModelResponse:
    response.trust_meta = meta
    return response


async def _display_currency(db, model: Model) -> str:
    """The model's currency setting, resolved model -> project -> built-in
    default (Bug-7189 / Bug-6660). The model response carries the live setting
    for authoring and the add-in. Published measure metadata serves XMLA."""
    return await get_setting(
        "locale.currency", tenant_session=db,
        model_id=model.id, project_id=model.project_id,
    )


async def _resolve_version_numbers(
    db, model: Model
) -> tuple[int | None, int | None]:
    """Return (last_saved_version_number, deployed_version_number).

    Both are None when the model has no saved versions. The deployed number
    is None when the model is undeployed even if saves exist. The frontend
    toolbar chip ("Saved v5", "Deployed v3") renders directly from these.
    """
    last_saved_row = await db.execute(
        select(ModelVersion.version_number)
        .where(ModelVersion.model_id == model.id)
        .order_by(ModelVersion.version_number.desc())
        .limit(1)
    )
    last_saved = last_saved_row.scalar_one_or_none()

    deployed_number: int | None = None
    if model.deployed_version_id is not None:
        deployed_row = await db.execute(
            select(ModelVersion.version_number).where(
                ModelVersion.id == model.deployed_version_id
            )
        )
        deployed_number = deployed_row.scalar_one_or_none()

    return last_saved, deployed_number


async def _decorate_response(db, model: Model) -> ModelResponse:
    response = ModelResponse.model_validate(model)
    last_saved, deployed_number = await _resolve_version_numbers(db, model)
    response.last_saved_version_number = last_saved
    response.deployed_version_number = deployed_number
    response.display_currency = await _display_currency(db, model)
    return _attach_trust(await _build_trust_meta(db, model), response)


@router.post(
    "",
    response_model=ModelResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_model(
    project_id: UUID,
    body: ModelCreate,
    current_user: CurrentUser = Depends(get_current_user),
) -> ModelResponse:
    refuse_ambiguous_slug(body.slug)
    async for db in get_tenant_db(current_user.tenant_id):
        async def _count_models() -> int:
            # Total models across the whole own tenant (all projects), not per project.
            r = await db.execute(select(func.count()).select_from(Model))
            return int(r.scalar() or 0)

        # Bug-6567: pass db so the count-then-create is serialised with an
        # advisory lock, preventing two concurrent model creates at cap-1.
        await enforce_create_cap("model", _count_models, db=db)

        existing = await db.execute(
            select(Model).where(Model.project_id == project_id, Model.slug == body.slug)
        )
        existing_model = existing.scalar_one_or_none()
        if existing_model:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Model with slug '{body.slug}' already exists",
            )
        # seed is a 12-char random string used for deterministic aggregate naming
        seed = secrets.token_hex(6)  # 6 bytes = 12 hex chars
        payload = body.model_dump(exclude_none=True)
        payload["display_name"] = payload.get("display_name") or body.slug
        payload["status"] = "active"
        model = Model(project_id=project_id, seed=seed, **payload)
        db.add(model)
        await db.flush()
        # Bug-6138: seed the canonical Technical persona so the hidden-columns
        # technical catalogue is live from creation, not only for models that
        # predate migration 0042. Same transaction as the model create.
        await seed_technical_persona(db, model.id)
        await audit(
            db, action="model.create", severity="info",
            actor_email=current_user.email,
            target_type="model", target_id=model.id,
            target_name=model.display_name,
        )
        await db.commit()
        await db.refresh(model)
        return await _decorate_response(db, model)


async def _decorate_models_batch(db, models: list[Model]) -> list[ModelResponse]:
    """Decorate many models with O(1) grouped queries instead of O(5/model).

    F-013-12: ``_decorate_response`` runs 2 version queries + 2 trust-meta
    queries per model. On a project with N models, ``GET /models`` issued 4N+
    round-trips, and the gateway fans this out per project on XMLA catalog
    discovery. This batches the version-number lookup, the latest-refresh
    lookup, and the source/connection lookup into one query each across all
    models in the project, then assembles per-model responses in memory.
    """
    if not models:
        return []
    model_ids = [m.id for m in models]

    # 1. Last-saved version number per model (max version_number).
    last_saved_rows = await db.execute(
        select(
            ModelVersion.model_id,
            func.max(ModelVersion.version_number),
        )
        .where(ModelVersion.model_id.in_(model_ids))
        .group_by(ModelVersion.model_id)
    )
    last_saved_by_model: dict[UUID, int] = {
        mid: n for mid, n in last_saved_rows.all()
    }

    # 2. Deployed version number per model (only for models with a pointer).
    deployed_pointer_ids = [
        m.deployed_version_id for m in models if m.deployed_version_id is not None
    ]
    deployed_number_by_version: dict[UUID, int] = {}
    if deployed_pointer_ids:
        dep_rows = await db.execute(
            select(ModelVersion.id, ModelVersion.version_number).where(
                ModelVersion.id.in_(deployed_pointer_ids)
            )
        )
        deployed_number_by_version = {vid: n for vid, n in dep_rows.all()}

    # 3. Latest aggregate refresh timestamp per model.
    refresh_rows = await db.execute(
        select(
            AggregateDefinition.model_id,
            func.max(AggregateDefinition.last_refreshed_at),
        )
        .where(
            AggregateDefinition.model_id.in_(model_ids),
            AggregateDefinition.last_refreshed_at.is_not(None),
        )
        .group_by(AggregateDefinition.model_id)
    )
    last_refresh_by_model: dict[UUID, Any] = {
        mid: ts for mid, ts in refresh_rows.all()
    }

    # 4. First DataSource per model + its connection type. Fetch all sources
    #    for the project's models, then resolve connection types in one pass.
    src_rows = await db.execute(
        select(DataSource).where(DataSource.model_id.in_(model_ids))
    )
    first_source_by_model: dict[UUID, DataSource] = {}
    for src in src_rows.scalars().all():
        # ORM has no created_at ordering guarantee here, but trust-meta only
        # needs *a* source; keep the first seen per model (matches the prior
        # single-row `.limit(1)` behaviour, which was itself unordered).
        first_source_by_model.setdefault(src.model_id, src)
    conn_ids = {
        s.project_connection_id for s in first_source_by_model.values()
    }
    conn_type_by_id: dict[UUID, str] = {}
    if conn_ids:
        conn_rows = await db.execute(
            select(ProjectConnection.id, ProjectConnection.connection_type).where(
                ProjectConnection.id.in_(conn_ids)
            )
        )
        conn_type_by_id = {cid: ctype for cid, ctype in conn_rows.all()}

    # Bug-9872: batch-load the latest version author per model so the owner
    # field is populated in one query for the whole list, matching the fix in
    # _build_trust_meta. Uses a window function to pick each model's highest
    # version_number author without N sub-selects.
    owner_sub = (
        select(
            ModelVersion.model_id,
            ModelVersion.created_by,
            func.row_number()
            .over(
                partition_by=ModelVersion.model_id,
                order_by=ModelVersion.version_number.desc(),
            )
            .label("rn"),
        )
        .where(ModelVersion.model_id.in_(model_ids))
        .subquery()
    )
    owner_rows = await db.execute(
        select(owner_sub.c.model_id, owner_sub.c.created_by).where(
            owner_sub.c.rn == 1
        )
    )
    owner_by_model: dict[UUID, str] = {
        mid: created_by for mid, created_by in owner_rows.all()
    }

    out: list[ModelResponse] = []
    for m in models:
        response = ModelResponse.model_validate(m)
        response.display_currency = await _display_currency(db, m)
        response.last_saved_version_number = last_saved_by_model.get(m.id)
        response.deployed_version_number = (
            deployed_number_by_version.get(m.deployed_version_id)
            if m.deployed_version_id is not None
            else None
        )
        ts = last_refresh_by_model.get(m.id)
        if ts is not None:
            last_refreshed = ts.isoformat()
        else:
            last_refreshed = m.updated_at.isoformat() if m.updated_at else None
        src = first_source_by_model.get(m.id)
        source_system: str | None = None
        if src is not None:
            source_system = conn_type_by_id.get(
                src.project_connection_id, src.source_type
            )
        meta = {
            "last_refreshed_at": last_refreshed,
            "source_system": source_system,
            "owner": owner_by_model.get(m.id, ""),
            "data_refreshed_at": _iso(m.data_refreshed_at),
        }
        out.append(_attach_trust(meta, response))
    return out


@router.get("", response_model=list[ModelResponse])
async def list_models(
    project_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
) -> list[ModelResponse]:
    # Codex-HIGH (Bug-8101 follow-up): authorize AND filter per model so a
    # MODEL-SCOPED viewer/model_viewer can browse (and only) their granted
    # model(s). The old require_role("viewer") route dependency 403'd them
    # because a list request carries no model_id, so only the project-wide
    # binding was consulted. resolve_listable_model_scope raises 403 when the
    # caller has no project access and otherwise returns None (all models) or
    # the exact set of visible model ids.
    _enforce_embed_project_scope(current_user, project_id)
    async for db in get_tenant_db(current_user.tenant_id):
        visible_scope, project_can_author, model_authoring = await resolve_listable_model_scope(
            db, current_user, project_id
        )
        result = await db.execute(
            select(Model).where(Model.project_id == project_id).order_by(Model.slug)
        )
        models = result.scalars().all()
        visible = [
            m for m in models
            if visible_scope is None or str(m.id).lower() in visible_scope
        ]
        responses = await _decorate_models_batch(db, visible)
        looker_catalogue_allowed = has_privileged_platform_role(current_user)
        for response in responses:
            response.looker_catalogue_allowed = looker_catalogue_allowed
            response.caller_can_author = model_authoring.get(
                str(response.id).lower(), project_can_author
            )
        return responses


@router.get("/{model_id}", response_model=ModelResponse)
async def get_model(
    project_id: UUID,
    model_id: UUID,
    http_response: Response,
    current_user: CurrentUser = Depends(get_current_user),
    _: None = require_role("viewer"),
) -> ModelResponse:
    _enforce_embed_project_scope(current_user, project_id)
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        m = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # The draft revision the Model Builder sends back with its writes
        # (shared/db/model_draft_revision.py).
        http_response.headers[MODEL_REVISION_HEADER] = str(m.dependency_revision or 0)
        response = await _decorate_response(db, m)
        # Bug-8101 / F-104-01 (spec D2): tell the Model Builder whether this
        # caller may author the model, so a read-only consumer (model_viewer /
        # viewer) opens the model read-only instead of the full authoring
        # canvas. Uses the same binding precedence as require_role; the backend
        # gate stays authoritative for every mutation.
        response.caller_can_author = await caller_has_role(
            db, current_user, project_id, "modeler", model_id=model_id
        )
        response.looker_catalogue_allowed = has_privileged_platform_role(current_user)
        # G-013-02: same binding precedence the revert route enforces
        # (require_role("admin")), so the Versions dialog can show Revert to a
        # project-scoped admin, not only a tenant/system admin.
        response.caller_can_admin = await caller_has_role(
            db, current_user, project_id, "admin", model_id=model_id
        )
        return response


@router.patch(
    "/{model_id}",
    response_model=ModelResponse,
    dependencies=[require_role("modeler")],
)
async def update_model(
    project_id: UUID,
    model_id: UUID,
    body: ModelUpdate,
    current_user: CurrentUser = Depends(get_current_user),
) -> ModelResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        # Bug-8437: a revert UPDATEs this row's scalars in place from the
        # snapshot (rehydrator step 5). Without the per-model definition lock a
        # rename / display-name / canvas-layout edit made during a revert is
        # silently discarded, or overwrites the just-restored value — no error,
        # no audit trail. Detection cannot close a lost update; mutual exclusion
        # can, which is why ``models`` stays OUT of the runtime write guard's
        # table set (guarding it would only re-introduce the ``bump_data_epoch``
        # flood that made the guard self-mute) and the race is closed HERE.
        #
        # READ-UNDER-LOCK: the ownership check IS the entity fetch, so the lock
        # is acquired first and the row is read under it (shared/db/model_lock.py
        # ordering contract).
        #
        # A rename or description edit from Explorer carries no editor
        # revision; it still moves the draft revision so open editors are told.
        record_draft_change()
        await acquire_model_definition_lock(db, model_id)
        m = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        updates = body.model_dump(exclude_unset=True)

        # The canvas sends only the layout entries it changed. They are applied
        # to the layout stored now, read under the lock, so entries another
        # write stored since the canvas loaded (a revert, another tab) stay.
        if "canvas_layout_changes" in updates:
            changes = updates.pop("canvas_layout_changes")
            if "canvas_layout" in updates:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Send either canvas_layout or canvas_layout_changes, not both.",
                )
            if changes is not None:
                updates["canvas_layout"] = apply_canvas_layout_changes(m.canvas_layout, changes)

        # ``ModelUpdate.target_id`` is a body foreign key to ``data_targets``,
        # applied by the blanket ``setattr`` loop below. RBAC proves only that
        # the caller may act in the PATH project; nothing proved the submitted
        # target belonged to it, and ``data_targets.id`` is tenant-schema-wide,
        # so a project-B target satisfies the foreign key and persists.
        #
        # This is the model-level twin of the aggregate-level hole Bug-8026
        # closed in ``aggregates.py::create_aggregate``, and it is the more
        # dangerous of the two: ``models.target_id`` is the model's DEFAULT
        # materialisation destination, so it is inherited by aggregates and
        # pockets created afterwards rather than scoped to one definition. A
        # DataTarget carries ``project_connection_id`` — live, Fernet-encrypted
        # source credentials (Bug-5325) — so a foreign value points this model's
        # CREATE TABLE AS and every scheduled refresh at another project's
        # source connection.
        #
        # Keyed on PRESENCE, not truthiness: an explicit ``null`` means "clear
        # the default target" and stays legal, exactly as ``targets.py``'s
        # delete path clears it. The check runs under the definition lock and
        # BEFORE the setattr loop, because the helper's SELECT autoflushes and a
        # guard placed afterwards would already have sent the unvalidated value
        # to the database.
        if "target_id" in updates:
            await ensure_ref_in_model(
                db,
                DataTarget,
                ref_id=updates["target_id"],
                model_id=model_id,
                project_id=project_id,
                field_name="target_id",
                noun="a data target",
            )

        # Bug-11005: the default drill-through columns are body ids too. Every
        # one must be a dimension of this model; the stored value keeps the
        # modeller's order, without duplicates, as strings (JSONB).
        if "default_drill_dimension_ids" in updates:
            updates["default_drill_dimension_ids"] = list(
                dict.fromkeys(updates["default_drill_dimension_ids"] or [])
            )
            await ensure_refs_in_model(
                db,
                Dimension,
                ref_ids=updates["default_drill_dimension_ids"],
                model_id=model_id,
                project_id=project_id,
                field_name="default_drill_dimension_ids",
                noun="a dimension",
            )
            updates["default_drill_dimension_ids"] = [
                str(dimension_id)
                for dimension_id in updates["default_drill_dimension_ids"]
            ] or None

        old_slug = m.slug
        new_slug = updates.get("slug")
        if new_slug and new_slug != old_slug:
            refuse_ambiguous_slug(new_slug)
            # Bug-6207 (owner decision A, 2026-09-29): the slug is the model's
            # connection name — part of the XMLA catalogue name and of every
            # saved JDBC/Excel/Power BI/Tableau connection. Once the model is
            # deployed it is frozen; the display name can still change.
            if m.deployed_version_id is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "The connection name (slug) of a deployed model cannot be "
                        "changed: saved Excel, Power BI, Tableau, JDBC and XMLA "
                        "connections use it. Change the display name instead, or "
                        "undeploy the model first."
                    ),
                )
            existing = await db.execute(
                select(Model).where(
                    Model.project_id == project_id,
                    Model.slug == new_slug,
                    Model.id != model_id,
                )
            )
            existing_model = existing.scalar_one_or_none()
            if existing_model:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Model with slug '{new_slug}' already exists",
                )
            if "display_name" not in updates and (not m.display_name or m.display_name == old_slug):
                updates["display_name"] = new_slug
        if "display_name" in updates and (updates["display_name"] is None or not str(updates["display_name"]).strip()):
            updates["display_name"] = new_slug or m.slug

        # Bug-9409 (F-102-26 = A): a change to ``include_all_measures`` is an
        # aggregate-shape decision, so record the transition explicitly rather
        # than leaving it as one entry in a list of field names. The lifecycle it
        # triggers is the EXISTING one, on the optimizer's next sweep — no new
        # mechanism and nothing destructive here:
        #   OFF -> ON : ``creator.backfill_include_all_measures`` retires and
        #               rebuilds each active aggregate with the wider measure
        #               set (it runs at the top of every ``_sweep_one_model``).
        #   ON -> OFF : injection stops, so every subsequent build materialises
        #               only what the workload asks for. Existing aggregates keep
        #               their columns — narrowing them here would remove a measure
        #               a BI client may already be querying. An aggregate the
        #               row-population gate refuses is NOT retired: the flywheel
        #               builds the narrow, servable artifact ALONGSIDE it
        #               (Bug-9209), and the wide one stays active until the
        #               per-model cap evicts it or an operator retires it. It is
        #               not dead weight either — a query whose own plan joins all
        #               of its relations is still served from it, which is why
        #               superseding it automatically is a product decision
        #               (docs/questions/questions_unprovable-aggregate-supersession.md),
        #               not a defect fix.
        include_all_change: tuple[bool, bool] | None = None
        if "include_all_measures" in updates:
            before = bool(m.include_all_measures)
            after = bool(updates["include_all_measures"])
            if before != after:
                include_all_change = (before, after)

        for key, val in updates.items():
            setattr(m, key, val)
        _detail: dict = {"fields": list(updates.keys())}
        if include_all_change is not None:
            _detail["include_all_measures"] = {
                "from": include_all_change[0],
                "to": include_all_change[1],
                "aggregate_lifecycle": (
                    "backfill_widens_active_aggregates_on_next_sweep"
                    if include_all_change[1]
                    else "new_builds_narrow_to_the_requested_measures"
                ),
            }
            logger.info(
                "Model %s include_all_measures %s -> %s; aggregate rebuild is "
                "handled by the optimizer sweep's existing retire/rebuild path "
                "(Bug-9409)",
                model_id, include_all_change[0], include_all_change[1],
            )
        await audit(
            db, action="model.update", severity="info",
            actor_email=current_user.email,
            target_type="model", target_id=m.id,
            target_name=m.display_name,
            detail=_detail,
        )
        await db.commit()

        if "canvas_layout" in updates:
            try:
                import asyncio
                from shared.git.model_repo import commit_layout as git_commit_layout
                target = await git_target(db, project_id)
                if target is None:
                    raise GitNotConfigured()
                await asyncio.to_thread(
                    git_commit_layout,
                    remote=target[0],
                    project_slug=target[1],
                    model_slug=m.slug,
                    layout_json=updates["canvas_layout"],
                    summary=None,
                    author_email=current_user.email or current_user.user_id,
                )
            except GitNotConfigured:
                pass
            except Exception:
                import logging
                logging.getLogger(__name__).warning(
                    "Git layout commit failed for model %s (non-fatal)",
                    model_id, exc_info=True,
                )

        await db.refresh(m)
        return await _decorate_response(db, m)


@router.delete(
    "/{model_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={200: {"description": "Deleted with remaining or unconfirmed table cleanup"}},
    # Model deletion is a model-level setup action: a project modeller owns the
    # full model lifecycle (create/edit/deploy/delete). Tenant/project admins
    # inherit it. Project rename/disable/delete stay above modeller — see the
    # Explorer RBAC matrix (docs/architecture/architecture_explorer-rbac-matrix.md).
    dependencies=[require_role("modeler")],
)
async def delete_model(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
) -> Response:
    async for db in get_tenant_db(current_user.tenant_id):
        m = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        model_name = m.display_name
        try:
            # A model may be deleted while others use it; their health reports the break.
            referring = await _dependent_measure_models(db, project_id, model_id)
            referring |= await models_reading_sources_of(db, [model_id])
            errors = await delete_model_cascade(db, model_id)
            if errors:
                await db.rollback()
                raise HTTPException(
                    status_code=500,
                    detail=f"Model deletion failed at: {'; '.join(errors)}",
                )
            manual_cleanup = delete_cleanup_detail(db, manual_cleanup_aggregates(db))
            await audit_required(
                db, action="model.delete", severity="critical",
                actor_email=current_user.email,
                target_type="model", target_id=model_id,
                target_name=model_name,
                detail=manual_cleanup or None,
            )
            await db.commit()
        except Exception as exc:
            if not is_retryable_delete_conflict(exc):
                raise
            await db.rollback()
            raise HTTPException(
                status_code=409,
                detail="Model deletion conflicted with another operation. Please retry.",
            ) from exc
        outcome = await finish_delete(
            db, current_user.tenant_id, manual_cleanup, model_id=model_id, project_id=project_id,
            referring_model_ids=referring,
        )
        await emit_webhook(current_user.tenant_id, "model.deleted", {
            "model_id": str(model_id),
            "model_name": model_name,
            "actor": current_user.email,
        })
        return outcome
