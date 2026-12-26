"""Saved pivot views — named pivot configurations per user."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StringConstraints
from sqlalchemy import or_, select
from sqlglot import exp, parse_one

from shared.aggregate_quantiles import aggregate_sql
from shared.auth.project_access import load_scoped_record
from shared.connector_qualify import identifier_node, render_node
from shared.db.models import Dimension, Measure, Model, ModelVersion, SavedPivotView, ScratchpadMeasure
from shared.db.session import get_tenant_db
from shared.schemas.domains.dimensions_measures import LEGACY_DEFAULT_AGG_SYNONYMS, VALID_DEFAULT_AGGS
from shared.schemas.domains.pivot_config import PIVOT_RECORD_COUNT_ID, PivotViewConfigModel
from shared.schemas.pydantic_models import (
    PivotConfigError,
    PivotConfigErrorCode,
    validate_pivot_config,
    validate_pivot_config_structure,
)
from shared.semantic.field_compatibility import deployed_model_rows
from shared.semantic.named_set_binding import build_binding_probe_sql
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import caller_has_role, require_role
from src.api._field_surface import bound_field_surface, require_target_surface, shared_field_rows
from src.api._saved_item_visibility import (
    LibraryScope, RequestedLibraryScope, SharedItemScope, shared_item_scope,
)
from src.api._scope import ensure_model_in_project
from src.api.named_set_visibility import probe_binds_batch

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/pivot-views",
    tags=["pivot-views"],
)


PivotName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class PivotViewCreate(BaseModel):
    name: PivotName
    measure_id: str
    row_dim_ids: list[str]
    col_dim_ids: list[str]
    config: dict | None = None
    is_shared: bool = False


class PivotViewUpdate(BaseModel):
    name: PivotName | None = None
    measure_id: str | None = None
    row_dim_ids: list[str] | None = None
    col_dim_ids: list[str] | None = None
    config: dict | None = None
    is_shared: bool | None = None


class PivotViewResponse(BaseModel):
    id: UUID
    model_id: UUID
    name: str
    measure_id: str
    row_dim_ids: list[str]
    col_dim_ids: list[str]
    config: dict | None
    created_by: str
    is_shared: bool
    # True when the requesting user owns this view. Drives the UI's
    # share control so only owners publish/unpublish (F-029-22).
    # Derived per-request, not stored.
    is_owner: bool
    # True when the caller may edit/delete this view: the owner always may,
    # and a modeler+ may edit/delete a SHARED view they do not own (Bug-5839).
    # Personal views of other users are never returned, so can_edit here only
    # ever elevates for shared views. Derived per-request, not stored.
    can_edit: bool
    created_at: str
    updated_at: str


def _raise_pivot_config_error(err: PivotConfigError) -> None:
    """Surface a typed pivot-config validation failure as HTTP 422.

    Bug-8161/8182/7442: the 422 body's ``detail`` carries the machine
    ``error_code`` (one of ``PivotConfigErrorCode``) PLUS the human ``message``.
    The client keys its ERROR_CODE_MAP off ``detail.error_code`` and never parses
    the prose ``message`` — that is the producer/consumer contract this lane
    establishes. A config-VALIDATION failure is a 422 (unprocessable request
    body), distinct from the 404 raised when the model or the view row is
    genuinely not found.
    """
    raise HTTPException(
        status_code=422,
        detail={"error_code": err.error_code.value, "message": err.message},
    )


async def _validate_pivot_refs(
    db, model: Model, measure_id: str, row_dim_ids: list[str], col_dim_ids: list[str]
) -> None:
    """Bug-5316: verify that the measure and dimension IDs belong to this model,
    rejecting dangling refs at save time rather than serving a broken view.

    FORMAT validation (the ``measure_id`` empty-vs-UUID contract of Bug-7442 and
    the dimension-id UUID shape) is performed FIRST by ``validate_pivot_config``
    at the route, so every id reaching this DB pass is already well-formed. This
    function therefore only confirms EXISTENCE, raising the typed 422 vocabulary
    (``UNKNOWN_MEASURE`` / ``UNKNOWN_DIMENSION``) on a dangling reference.

    Bug-6412: the pivot panel legitimately supports a synthetic first measure —
    the built-in Record Count, a per-user scratchpad measure, or no measure yet.
    The frontend sends an empty ``measure_id`` in those cases and the
    authoritative selection travels in ``config.measureSelections``. An empty
    pointer means "no primary model measure" and skips the measure existence
    check; the dangling-ref guard still applies to every dimension id.
    """
    model_id = model.id
    deployed = None
    if model.deployed_version_id is not None:
        version = await load_scoped_record(
            db, ModelVersion, model.deployed_version_id, model_id=model_id
        )
        if version is not None:
            deployed = deployed_model_rows(version.snapshot_json)
        if deployed is None:
            raise HTTPException(status_code=409, detail="Deployed model is unavailable")

    # Existence check for the primary model-measure pointer (skipped when empty).
    if measure_id:
        primary_id = UUID(measure_id)
        if deployed is None:
            m = await load_scoped_record(db, Measure, primary_id, model_id=model_id)
            exists = m is not None
        else:
            exists = any(row.get("id") == str(primary_id) for row in deployed["measures"])
        if not exists:
            _raise_pivot_config_error(
                PivotConfigError(
                    error_code=PivotConfigErrorCode.UNKNOWN_MEASURE,
                    message="measure_id does not belong to this model",
                )
            )

    # Existence check for every row/col dimension id.
    all_dim_ids: list[UUID] = [UUID(raw_id) for raw_id in (*row_dim_ids, *col_dim_ids)]
    if all_dim_ids:
        if deployed is None:
            result = await db.execute(
                select(Dimension.id).where(
                    Dimension.id.in_(all_dim_ids), Dimension.model_id == model_id,
                )
            )
            found = {str(value) for value in result.scalars().all()}
        else:
            found = {row.get("id") for row in [
                *deployed["dimensions"], *(version.snapshot_json.get("conformed_dimensions") or []),
            ]}
        missing = [str(d) for d in all_dim_ids if str(d) not in found]
        if missing:
            _raise_pivot_config_error(
                PivotConfigError(
                    error_code=PivotConfigErrorCode.UNKNOWN_DIMENSION,
                    message=f"Dimension IDs not found in this model: {', '.join(missing)}",
                )
            )


async def _refuse_personal_measures(db, model_id: UUID, measure_id: str, config: dict | None) -> None:
    """Refuse a shared view that selects a scratchpad measure.

    Such a measure exists only for its author, so no recipient could open the view.
    """
    refs = set()
    for ref in PivotViewConfigModel.model_validate(config or {}).measure_ids(measure_id):
        try:
            refs.add(UUID(ref))
        except ValueError:
            continue  # Record Count, or a historical identifier
    if refs and (await db.execute(
        select(ScratchpadMeasure.id)
        .where(ScratchpadMeasure.model_id == model_id, ScratchpadMeasure.id.in_(refs))
        .limit(1)
    )).scalar_one_or_none() is not None:
        _raise_pivot_config_error(PivotConfigError(
            error_code=PivotConfigErrorCode.PERSONAL_MEASURE,
            message="This view uses personal scratchpad measures, which other users cannot see. "
                    "Remove them before sharing.",
        ))


def _to_response(row: SavedPivotView, *, owner: str, can_edit: bool) -> PivotViewResponse:
    return PivotViewResponse(
        id=row.id,
        model_id=row.model_id,
        name=row.name,
        measure_id=row.measure_id,
        row_dim_ids=json.loads(row.row_dim_ids) if row.row_dim_ids else [],
        col_dim_ids=json.loads(row.col_dim_ids) if row.col_dim_ids else [],
        config=json.loads(row.config_json) if row.config_json else None,
        created_by=row.created_by,
        is_shared=row.is_shared,
        is_owner=row.created_by == owner,
        can_edit=can_edit,
        created_at=row.created_at.isoformat(),
        updated_at=row.updated_at.isoformat(),
    )


@dataclass(frozen=True)
class SharedPivotScope:
    recipient: SharedItemScope
    measures: dict[str, str]
    default_aggregations: dict[str, str]
    axes: dict[str, str]
    filters: dict[str, str]


async def _shared_view_scope(
    db, model: Model, current_user: CurrentUser, *,
    requested: RequestedLibraryScope,
) -> SharedPivotScope | None:
    if model.deployed_version_id is None:
        return None
    scope = await shared_item_scope(
        db, model.id, current_user, requested,
    )
    if scope is None:
        return None
    model_id = str(model.id)
    version_id = str(model.deployed_version_id)
    try:
        surface = require_target_surface(
            await bound_field_surface(
                model_id, current_user, persona_id=scope.persona_id,
                fact_group_id=scope.fact_group_id, expected_deployed_version_id=version_id,
                model_personas=requested.model_persona, model_fact_groups=requested.model_fact_group,
            ),
            model_id=model_id, version_id=version_id,
        )
        if surface["persona_id"] != scope.persona_id or (
            scope.fact_group_id is not None and surface["fact_group_id"] != scope.fact_group_id
        ):
            return None
        measures = dict(zip(surface["measures"], surface["measure_names"], strict=True))
        axes = dict(zip(surface["dimensions"], surface["dimension_names"], strict=True))
        shared = {field["id"]: field["name"] for field in shared_field_rows(surface)}
        axes.update(shared)
        filter_ids = surface.get("filter_dimensions", [])
        filters = {field_id: axes[field_id] for field_id in [*filter_ids, *shared] if field_id in axes}
        version = await load_scoped_record(
            db, ModelVersion, model.deployed_version_id, model_id=model.id
        )
        rows = deployed_model_rows(version.snapshot_json) if version is not None else None
        if rows is None:
            return None
        default_aggregations = {
            row["id"]: row.get("default_agg") or "sum" for row in rows["measures"]
        }
        # A filter-only field has an ID but no name in the projection surface.
        missing_filter_ids = set(filter_ids) - filters.keys()
        filters.update({
            row["id"]: row["name"] for row in rows["dimensions"] if row.get("id") in missing_filter_ids
        })
    except (HTTPException, KeyError, ValueError, TypeError):
        return None
    return SharedPivotScope(scope, measures, default_aggregations, axes, filters)


def _pivot_probe_aggregates(
    columns: list[tuple[str, str]], scope: SharedPivotScope,
) -> list[str]:
    aggregates = []
    for ref, aggregation in columns:
        if ref == PIVOT_RECORD_COUNT_ID:
            aggregates.append("COUNT(*)")
            continue
        field_id = str(UUID(ref))
        column = render_node(identifier_node(scope.measures[field_id], strip_existing=False), "postgresql")
        if not aggregation:
            aggregates.append(column)
            continue
        if aggregation not in VALID_DEFAULT_AGGS and aggregation not in LEGACY_DEFAULT_AGG_SYNONYMS:
            raise ValueError("Unsupported pivot aggregation")
        aggregates.append(aggregate_sql(aggregation, column))
    return aggregates


def _shared_view_candidate(
    response: PivotViewResponse, scope: SharedPivotScope, *, model_slug: str,
) -> tuple[PivotViewResponse, str | None] | None:
    try:
        parsed = PivotViewConfigModel.model_validate(response.config if response.config is not None else {})
        config, columns, slicers = parsed.shared_content(response.measure_id, scope.default_aggregations)
        response.config = config if response.config is not None else None
        if not any(ref == response.measure_id for ref, _ in columns):
            response.measure_id = ""
        axes = set(response.row_dim_ids) | set(response.col_dim_ids)
        if not axes and not columns and not slicers:
            return response, None
        sql = build_binding_probe_sql(
            model_relation=model_slug,
            dimension_columns=[scope.axes[str(UUID(ref))] for ref in sorted(axes)],
            measure_aggregates=_pivot_probe_aggregates(columns, scope) or (
                ["COUNT(*)"] if slicers and not axes else []
            ),
        )
        if not axes and any(not aggregation for _, aggregation in columns):
            sql += " GROUP BY ()"
        if slicers:
            # Test the slicers in WHERE, where the router determines their
            # applicability to the full Values and axes selection.
            predicate = exp.and_(*[
                exp.Not(this=exp.Is(
                    this=exp.Column(this=identifier_node(scope.filters[str(UUID(ref))], strip_existing=False)),
                    expression=exp.Null(),
                ))
                for ref in sorted(slicers)
            ])
            sql = parse_one(sql, read="postgres").where(predicate).sql(dialect="postgres")
    except (KeyError, ValueError, TypeError):
        # Legacy rows can carry an unparseable layout or dangling references.
        return None
    return response, sql


async def _bind_shared_views(
    model: Model, current_user: CurrentUser, scope: SharedPivotScope, statements: list[str],
) -> list[bool]:
    return await probe_binds_batch(
        model_id=model.id, statements=statements, persona_id=scope.recipient.persona_id,
        bearer=current_user.raw_token, fact_group_id=scope.recipient.fact_group_id,
        model_personas=scope.recipient.model_personas, model_fact_groups=scope.recipient.model_fact_groups,
        expected_deployed_version_id=str(model.deployed_version_id),
        saved_item=True,
    )


async def _require_shared_view(
    response: PivotViewResponse, model: Model, current_user: CurrentUser, scope: SharedPivotScope | None,
) -> PivotViewResponse:
    if scope is not None:
        candidate = _shared_view_candidate(response, scope, model_slug=model.slug)
        if candidate is not None:
            response, sql = candidate
            if sql is None or (await _bind_shared_views(model, current_user, scope, [sql]))[0]:
                return response
    raise HTTPException(status_code=404, detail="Pivot view not found")


def _owner_or_shared(owner: str):
    return or_(SavedPivotView.created_by == owner, SavedPivotView.is_shared.is_(True))


async def _load_visible_view(
    db, model: Model, current_user: CurrentUser, view_id: UUID, *,
    requested: RequestedLibraryScope,
) -> tuple[SavedPivotView, SharedPivotScope | None]:
    owner = current_user.email or current_user.user_id
    view = await db.scalar(
        select(SavedPivotView)
        .where(
            SavedPivotView.id == view_id,
            SavedPivotView.model_id == model.id,
            _owner_or_shared(owner),
        )
    )
    if view is None:
        raise HTTPException(status_code=404, detail="Pivot view not found")
    scope = None
    if view.created_by != owner:
        if view.is_shared:
            scope = await _shared_view_scope(
                db, model, current_user, requested=requested,
            )
        if scope is None:
            raise HTTPException(status_code=404, detail="Pivot view not found")
        try:
            response = _to_response(view, owner=owner, can_edit=False)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=404, detail="Pivot view not found") from exc
        await _require_shared_view(response, model, current_user, scope)
    return view, scope


async def _lock_view(db, view: SavedPivotView) -> SavedPivotView:
    locked = await db.scalar(
        select(SavedPivotView).where(
            SavedPivotView.id == view.id,
            SavedPivotView.model_id == view.model_id,
            SavedPivotView.created_by == view.created_by,
            SavedPivotView.is_shared == view.is_shared,
            SavedPivotView.measure_id == view.measure_id,
            SavedPivotView.row_dim_ids == view.row_dim_ids,
            SavedPivotView.col_dim_ids == view.col_dim_ids,
            SavedPivotView.config_json == view.config_json,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if locked is None:
        raise HTTPException(status_code=404, detail="Pivot view not found")
    return locked


async def _authorize_view_mutation(
    db,
    current_user: CurrentUser,
    project_id: UUID,
    model_id: UUID,
    view: SavedPivotView,
) -> None:
    """Authorise an edit/delete on a pivot view (Bug-5839).

    Ownership model: a view's owner may always modify it. A modeler+ may also
    modify a shared view if it is visible in their own scope. A view the caller
    can see but lacks the modeler role for yields 403.
    """
    owner = current_user.email or current_user.user_id
    if view.created_by == owner:
        return
    if view.is_shared:
        if await caller_has_role(db, current_user, project_id, "modeler", model_id=model_id):
            return
        raise HTTPException(
            status_code=403,
            detail="Only the view owner or a modeler can modify a shared pivot view",
        )
    raise HTTPException(status_code=404, detail="Pivot view not found")


@router.get("", response_model=list[PivotViewResponse], dependencies=[require_role("viewer")])
async def list_pivot_views(
    project_id: UUID,
    model_id: UUID,
    requested: LibraryScope,
    # Bug-6423: fail closed to match the stricter sibling read endpoints
    # (saved_queries list/get both use forbid_embed_user). Embed tokens are
    # scoped BI-client grants and must not enumerate a user's saved pivot
    # views — reads across the two libraries now behave consistently.
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[PivotViewResponse]:
    owner = current_user.email or current_user.user_id
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        rows = await db.execute(
            select(SavedPivotView)
            .where(
                SavedPivotView.model_id == model_id,
                _owner_or_shared(owner),
            )
            .order_by(SavedPivotView.name)
        )
        # Bug-5839: the modeler-role grant is model-wide, so resolve it once
        # per request rather than per row. A modeler may edit/delete shared
        # views they do not own.
        is_modeler_plus = await caller_has_role(
            db, current_user, project_id, "modeler", model_id=model_id
        )
        views = rows.scalars().all()
        scope = None
        if any(view.created_by != owner for view in views):
            scope = await _shared_view_scope(
                db, model, current_user, requested=requested,
            )
        responses = {}
        candidates = []
        for view in views:
            if view.created_by == owner:
                responses[view.id] = _to_response(view, owner=owner, can_edit=True)
            elif scope is not None:
                try:
                    response = _to_response(view, owner=owner, can_edit=is_modeler_plus)
                except (ValueError, TypeError):
                    continue
                candidate = _shared_view_candidate(response, scope, model_slug=model.slug)
                if candidate is not None:
                    response, sql = candidate
                    if sql is None:
                        responses[view.id] = response
                    else:
                        candidates.append((response, sql))
        if scope is not None and candidates:
            verdicts = await _bind_shared_views(model, current_user, scope, [sql for _, sql in candidates])
            responses.update({
                response.id: response
                for (response, _), binds in zip(candidates, verdicts, strict=True) if binds
            })
        return [responses[view.id] for view in views if view.id in responses]
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post("", response_model=PivotViewResponse, status_code=201, dependencies=[require_role("viewer")])
async def create_pivot_view(
    project_id: UUID,
    model_id: UUID,
    body: PivotViewCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PivotViewResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-8161/8182/7442: typed structural + format validation of the config
        # blob and reference-id shapes (no DB). A failure is a typed 422 the
        # client can map, not opaque prose.
        cfg_err = validate_pivot_config(
            body.config, body.measure_id, body.row_dim_ids, body.col_dim_ids
        )
        if cfg_err is not None:
            _raise_pivot_config_error(cfg_err)
        # Bug-5316: confirm the (now well-formed) referenced IDs exist in this model.
        await _validate_pivot_refs(db, model, body.measure_id, body.row_dim_ids, body.col_dim_ids)
        if body.is_shared:
            await _refuse_personal_measures(db, model_id, body.measure_id, body.config)
        owner = current_user.email or current_user.user_id
        view = SavedPivotView(
            model_id=model_id,
            name=body.name,
            measure_id=body.measure_id,
            row_dim_ids=json.dumps(body.row_dim_ids),
            col_dim_ids=json.dumps(body.col_dim_ids),
            config_json=json.dumps(body.config) if body.config else None,
            created_by=owner,
            is_shared=body.is_shared,
        )
        db.add(view)
        await db.commit()
        await db.refresh(view)
        # The creator always owns and can edit the view they just saved.
        return _to_response(view, owner=owner, can_edit=True)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.patch("/{view_id}", response_model=PivotViewResponse, dependencies=[require_role("viewer")])
async def update_pivot_view(
    project_id: UUID,
    model_id: UUID,
    view_id: UUID,
    body: PivotViewUpdate,
    requested: LibraryScope,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PivotViewResponse:
    owner = current_user.email or current_user.user_id
    # Only the fields the caller actually supplied are applied; an explicit
    # ``config: null`` therefore clears the stored configuration rather than
    # being silently skipped (F-029-11).
    supplied = body.model_dump(exclude_unset=True)
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        view, scope = await _load_visible_view(
            db, model, current_user, view_id, requested=requested,
        )
        is_owner = view.created_by == owner
        # Bug-5839: owner, or a modeler+ on a shared view they do not own.
        await _authorize_view_mutation(db, current_user, project_id, model_id, view)
        # Bug-5839 (share boundary): publishing/unpublishing stays OWNER-ONLY.
        # A modeler admitted above to edit a shared view must not flip it to
        # personal (which would hide the owner's view from everyone else) or
        # publish it. Only the owner may change is_shared.
        if (
            "is_shared" in supplied
            and supplied["is_shared"] is not None
            and supplied["is_shared"] != view.is_shared
            and not is_owner
        ):
            raise HTTPException(
                status_code=403,
                detail="Only the view owner can change sharing",
            )
        # Bug-5316: validate any updated IDs belong to this model.
        updated_measure = supplied.get("measure_id") if "measure_id" in supplied and supplied["measure_id"] is not None else None
        updated_rows = supplied.get("row_dim_ids") if "row_dim_ids" in supplied and supplied["row_dim_ids"] is not None else None
        updated_cols = supplied.get("col_dim_ids") if "col_dim_ids" in supplied and supplied["col_dim_ids"] is not None else None
        # Use the supplied value or fall back to the existing stored value.
        eff_measure = updated_measure if updated_measure is not None else view.measure_id
        eff_rows = updated_rows if updated_rows is not None else (json.loads(view.row_dim_ids) if view.row_dim_ids else [])
        eff_cols = updated_cols if updated_cols is not None else (json.loads(view.col_dim_ids) if view.col_dim_ids else [])
        eff_config = supplied["config"] if "config" in supplied else (json.loads(view.config_json) if view.config_json else None)
        # Bug-6412: validate whenever the measure pointer is supplied (even an
        # explicit "" that clears it), dims change, or a new config is supplied —
        # an empty measure_id skips only the measure existence check, never the
        # dimension checks.
        refs_touched = "measure_id" in supplied or updated_rows is not None or updated_cols is not None
        # Bug-8161 (review B2): publishing a view tenant-wide must revalidate the
        # EFFECTIVE (here: stored) config first. A personal view whose config was
        # persisted BEFORE this typed contract could otherwise be shared and crash
        # every other user's loader. A false->true is_shared transition therefore
        # forces structural validation even when no config/refs are supplied;
        # raising here (before the is_shared write below) leaves the flag unflipped.
        is_publishing = (
            "is_shared" in supplied
            and supplied["is_shared"] is True
            and view.is_shared is False
        )
        if refs_touched or "config" in supplied:
            # Bug-8161/8182/7442: typed structural + format validation first (no DB).
            cfg_err = validate_pivot_config(eff_config, eff_measure, eff_rows, eff_cols)
            if cfg_err is not None:
                _raise_pivot_config_error(cfg_err)
        elif is_publishing:
            # Pure publish (no config/refs supplied): revalidate only the config
            # STRUCTURE — the loader-crash vector a shared view must not carry.
            # A legacy measure_id/dimension pointer is a referential matter, not a
            # share-safety one, so it is NOT re-rejected here (review B2).
            cfg_err = validate_pivot_config_structure(eff_config)
            if cfg_err is not None:
                _raise_pivot_config_error(cfg_err)
        if refs_touched:
            await _validate_pivot_refs(db, model, eff_measure, eff_rows, eff_cols)
        stays_shared = view.is_shared and supplied.get("is_shared") is not False
        if is_publishing or (stays_shared and ("measure_id" in supplied or "config" in supplied)):
            await _refuse_personal_measures(db, model_id, eff_measure, eff_config)

        shared_preview = None
        if not is_owner:
            preview = _to_response(view, owner=owner, can_edit=True).model_copy(update={
                "measure_id": eff_measure, "row_dim_ids": eff_rows,
                "col_dim_ids": eff_cols, "config": eff_config,
            })
            shared_preview = await _require_shared_view(preview, model, current_user, scope)

        view = await _lock_view(db, view)
        if "name" in supplied and supplied["name"] is not None:
            view.name = supplied["name"]
        if "measure_id" in supplied and supplied["measure_id"] is not None:
            view.measure_id = supplied["measure_id"]
        if "row_dim_ids" in supplied and supplied["row_dim_ids"] is not None:
            view.row_dim_ids = json.dumps(supplied["row_dim_ids"])
        if "col_dim_ids" in supplied and supplied["col_dim_ids"] is not None:
            view.col_dim_ids = json.dumps(supplied["col_dim_ids"])
        if "config" in supplied:
            view.config_json = (
                json.dumps(supplied["config"]) if supplied["config"] is not None else None
            )
        if "is_shared" in supplied and supplied["is_shared"] is not None:
            view.is_shared = supplied["is_shared"]
        await db.flush()
        await db.refresh(view)
        response = _to_response(view, owner=owner, can_edit=True)
        if shared_preview is not None:
            response.measure_id = shared_preview.measure_id
            response.config = shared_preview.config
        await db.commit()
        return response
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.delete("/{view_id}", status_code=204, dependencies=[require_role("viewer")])
async def delete_pivot_view(
    project_id: UUID,
    model_id: UUID,
    view_id: UUID,
    requested: LibraryScope,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        view, _scope = await _load_visible_view(
            db, model, current_user, view_id, requested=requested,
        )
        # Bug-5839: owner, or a modeler+ on a shared view they do not own.
        await _authorize_view_mutation(db, current_user, project_id, model_id, view)
        view = await _lock_view(db, view)
        await db.delete(view)
        await db.commit()
        return
    raise HTTPException(status_code=500, detail="DB session exhausted")
