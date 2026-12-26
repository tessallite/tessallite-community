"""Saved Query Library API — CRUD endpoints for saved queries per model."""
from __future__ import annotations

from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, or_, select

from src.api._gateway import gateway_post
from shared.db.models import Model, SavedQuery
from shared.db.session import get_tenant_db
from shared.db.transaction_release import release_task_sessions
from shared.semantic.saved_item_sql import comment_free_saved_sql
from shared.schemas.domains.governance_advanced import validate_saved_sql
from shared.schemas.pydantic_models import (
    SavedQueryCreate,
    SavedQueryResponse,
    SavedQueryUpdate,
)
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import caller_has_role, require_role
from src.api._model_lock import acquire_model_definition_lock
from src.api._saved_item_visibility import (
    LibraryScope, RequestedLibraryScope, SharedItemScope, requested_library_scope,
    shared_item_scope,
)
from src.api._scope import ensure_model_in_project
from src.api.named_set_visibility import probe_binds_batch

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/saved-queries",
    tags=["saved-queries"],
)


def _caller_identity(current_user: CurrentUser) -> str:
    return current_user.email or current_user.user_id


async def _bind_shared_sql(
    model: Model, current_user: CurrentUser, scope: SharedItemScope, statements: list[str],
) -> list[bool]:
    return await probe_binds_batch(
        model_id=model.id, statements=statements, persona_id=scope.persona_id,
        bearer=current_user.raw_token, fact_group_id=scope.fact_group_id, saved_item=True,
        model_personas=scope.model_personas, model_fact_groups=scope.model_fact_groups,
        expected_deployed_version_id=str(model.deployed_version_id) if model.deployed_version_id else None,
    )


async def _bind_shared_dax(
    model: Model, current_user: CurrentUser, scope: SharedItemScope, statements: list[str],
) -> list[str | None]:
    if not statements:
        return []
    try:
        response = await gateway_post("saved-dax/bind", current_user.raw_token, {
            "project_id": str(model.project_id), "model_id": str(model.id),
            "deployed_version_id": str(model.deployed_version_id),
            "persona_id": scope.persona_id, "fact_group_id": scope.fact_group_id,
            "model_personas": scope.model_personas, "model_fact_groups": scope.model_fact_groups,
            "statements": statements,
        })
        response.raise_for_status()
        texts = response.json()
        if isinstance(texts, list) and len(texts) == len(statements) and all(
            text is None or isinstance(text, str) for text in texts
        ):
            return texts
    except (httpx.HTTPError, OSError, ValueError):
        pass
    return [None] * len(statements)


async def _shared_query_texts(
    model: Model, current_user: CurrentUser, scope: SharedItemScope | None,
    definitions: list[tuple[str | None, str]],
) -> list[str | None]:
    texts: list[str | None] = [None] * len(definitions)
    if scope is None or model.deployed_version_id is None:
        return texts
    sql, dax = {}, {}
    for position, (text, query_type) in enumerate(definitions):
        if not text:
            continue
        if query_type == "sql" and (clean := comment_free_saved_sql(text)) is not None:
            sql[position] = clean
        elif query_type == "dax":
            dax[position] = text
    if sql or dax:
        # The gateway loads metadata from this service under the same bearer.
        # Release our read transaction so that request can acquire a connection.
        await release_task_sessions()
    if sql:
        verdicts = await _bind_shared_sql(model, current_user, scope, list(sql.values()))
        for (position, statement), binds in zip(sql.items(), verdicts, strict=True):
            if binds:
                texts[position] = statement
    if dax:
        admitted = await _bind_shared_dax(model, current_user, scope, list(dax.values()))
        for position, statement in zip(dax, admitted, strict=True):
            texts[position] = statement
    return texts


async def _require_bindable_query(
    model: Model, current_user: CurrentUser, scope: SharedItemScope | None,
    query_text: str | None, query_type: str,
) -> str:
    (text,) = await _shared_query_texts(model, current_user, scope, [(query_text, query_type)])
    if text is not None:
        return text
    raise HTTPException(status_code=404, detail="Saved query not found")


async def visible_saved_query_ids(
    db, model_id: UUID, current_user: CurrentUser, query_ids: set[UUID],
) -> frozenset[str]:
    """Apply the library's ordinary read scope to rename-impact candidates."""
    if not query_ids:
        return frozenset()
    model = await db.get(Model, model_id, populate_existing=True)
    if model is None:
        return frozenset()
    owner = _caller_identity(current_user)
    rows = (await db.scalars(select(SavedQuery).where(
        SavedQuery.model_id == model_id,
        SavedQuery.id.in_(query_ids),
        or_(SavedQuery.created_by == owner, SavedQuery.is_shared.is_(True)),
    ))).all()
    scope = await shared_item_scope(
        db, model.id, current_user, requested_library_scope(),
    ) if any(row.created_by != owner for row in rows) else None
    visible: set[str] = set()
    for start in range(0, len(rows), 100):
        page = await _visible_query_rows(model, current_user, rows[start:start + 100], scope)
        visible.update(str(row.id) for row, _ in page)
    return frozenset(visible)


async def _visible_query_rows(
    model: Model, current_user: CurrentUser, rows: list[SavedQuery], scope: SharedItemScope | None,
) -> list[tuple[SavedQuery, str]]:
    owner = _caller_identity(current_user)
    candidates = [row for row in rows if row.created_by != owner and row.is_shared]
    texts = await _shared_query_texts(
        model, current_user, scope, [(row.query_text, row.query_type) for row in candidates],
    )
    shared_texts = {row.id: text for row, text in zip(candidates, texts, strict=True) if text is not None}
    return [
        (row, row.query_text if row.created_by == owner else shared_texts[row.id])
        for row in rows if row.created_by == owner or row.id in shared_texts
    ]


async def _load_visible_query(
    db,
    *,
    model: Model,
    query_id: UUID,
    current_user: CurrentUser,
    requested: RequestedLibraryScope,
) -> tuple[SavedQuery, SharedItemScope | None, str]:
    owner = _caller_identity(current_user)
    statement = select(SavedQuery).where(
        SavedQuery.id == query_id,
        SavedQuery.model_id == model.id,
        or_(SavedQuery.created_by == owner, SavedQuery.is_shared.is_(True)),
    )
    result = await db.execute(statement)
    query = result.scalar_one_or_none()
    if query is None:
        raise HTTPException(status_code=404, detail="Saved query not found")
    scope = None
    sql = query.query_text
    if query.created_by != owner:
        scope = await shared_item_scope(
            db, model.id, current_user, requested,
        )
        sql = await _require_bindable_query(model, current_user, scope, query.query_text, query.query_type)
    return query, scope, sql


async def _lock_query(db, query: SavedQuery) -> SavedQuery:
    # An edit must apply to the same definition and sharing state that passed
    # the unlocked visibility and mutation checks.
    locked = await db.scalar(
        select(SavedQuery).where(
            SavedQuery.id == query.id,
            SavedQuery.model_id == query.model_id,
            SavedQuery.created_by == query.created_by,
            SavedQuery.is_shared == query.is_shared,
            SavedQuery.query_type == query.query_type,
            SavedQuery.query_text == query.query_text,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if locked is None:
        raise HTTPException(status_code=404, detail="Saved query not found")
    return locked


async def _lock_saved_query_write(db, model_id: UUID, epoch: int) -> None:
    await acquire_model_definition_lock(db, model_id)
    current_epoch = await db.scalar(select(Model.deploy_epoch).where(Model.id == model_id))
    if current_epoch is None or current_epoch != epoch:
        raise HTTPException(
            status_code=409,
            detail="The model was published while saving this query. Reload the model and retry.",
        )


async def _visible_query_page(
    db, model: Model, current_user: CurrentUser, *, limit: int, offset: int,
    requested: RequestedLibraryScope,
) -> list[tuple[SavedQuery, str]]:
    owner = _caller_identity(current_user)
    base = (
        select(SavedQuery)
        .where(
            SavedQuery.model_id == model.id,
            or_(SavedQuery.created_by == owner, SavedQuery.is_shared.is_(True)),
        )
        .order_by(SavedQuery.updated_at.desc(), SavedQuery.id)
        .limit(100)
    )
    # Read one batch at a time so no server cursor keeps the transaction open
    # while the gateway resolves the recipient's metadata.
    statement = base
    scope = None
    scope_checked = False
    page = []
    while rows := (await db.execute(statement)).scalars().all():
        candidates = [q for q in rows if q.created_by != owner]
        if candidates and not scope_checked:
            scope = await shared_item_scope(db, model.id, current_user, requested)
            scope_checked = True
        visible = await _visible_query_rows(model, current_user, rows, scope)
        page.extend(visible[offset:offset + limit - len(page)])
        if len(page) == limit or len(rows) < 100:
            break
        offset = max(0, offset - len(visible))
        last = rows[-1]
        statement = base.where(or_(
            SavedQuery.updated_at < last.updated_at,
            and_(SavedQuery.updated_at == last.updated_at, SavedQuery.id > last.id),
        ))
    return page


async def _can_edit(
    db,
    current_user: CurrentUser,
    project_id: UUID,
    model_id: UUID,
    *,
    is_owner: bool,
) -> bool:
    """Bug-5983: mirrors ``_require_owner_or_modeler`` as a boolean check so
    the response contract can tell the frontend whether edit/delete controls
    are actually usable, not just whether the caller happens to be the
    owner. ``is_owner`` short-circuits the role lookup for the common case.
    """
    if is_owner:
        return True
    return await caller_has_role(
        db, current_user, project_id, "modeler", model_id=model_id
    )


async def _require_owner_or_modeler(
    db,
    current_user: CurrentUser,
    project_id: UUID,
    model_id: UUID,
    query: SavedQuery,
) -> None:
    """Authorise a mutation (edit/delete) on a shared saved query.

    Saved queries are personal by default. For a shared query, only its owner or
    a modeler+ may change or destroy it — a viewer cannot rewrite or delete a
    colleague's query. ``created_by`` records the owner's email at create time;
    we compare it to the caller's email, and otherwise require the modeler role
    via the same binding precedence as ``require_role``.
    """
    caller_identity = _caller_identity(current_user)
    if query.created_by == caller_identity:
        return
    if not query.is_shared:
        raise HTTPException(status_code=404, detail="Saved query not found")
    if await caller_has_role(
        db, current_user, project_id, "modeler", model_id=model_id
    ):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Only the query owner or a modeler can modify this saved query",
    )


@router.get("", response_model=list[SavedQueryResponse])
async def list_saved_queries(
    project_id: UUID,
    model_id: UUID,
    requested: LibraryScope,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("viewer"),
) -> list[SavedQueryResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        caller_identity = _caller_identity(current_user)
        rows = await _visible_query_page(
            db, model, current_user, limit=limit, offset=offset,
            requested=requested,
        )
        # Bug-5983: the modeler-role mutation grant is model-wide (not
        # per-row), so resolve it once per request rather than once per
        # saved query.
        is_modeler_plus = await caller_has_role(
            db, current_user, project_id, "modeler", model_id=model_id
        )
        responses = []
        for q, sql in rows:
            resp = SavedQueryResponse.model_validate(q)
            resp.query_text = sql
            resp.is_owner = q.created_by == caller_identity
            resp.can_edit = resp.is_owner or (q.is_shared and is_modeler_plus)
            responses.append(resp)
        return responses


@router.get("/{query_id}", response_model=SavedQueryResponse)
async def get_saved_query(
    project_id: UUID,
    model_id: UUID,
    query_id: UUID,
    requested: LibraryScope,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("viewer"),
) -> SavedQueryResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        caller_identity = _caller_identity(current_user)
        q, _scope, sql = await _load_visible_query(
            db, model=model, query_id=query_id, current_user=current_user,
            requested=requested,
        )
        resp = SavedQueryResponse.model_validate(q)
        resp.query_text = sql
        resp.is_owner = q.created_by == caller_identity
        resp.can_edit = await _can_edit(
            db, current_user, project_id, model_id, is_owner=resp.is_owner
        )
        return resp


@router.post(
    "",
    response_model=SavedQueryResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("viewer")],
)
async def create_saved_query(
    project_id: UUID,
    model_id: UUID,
    body: SavedQueryCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> SavedQueryResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await _lock_saved_query_write(db, model_id, model.deploy_epoch)
        q = SavedQuery(
            model_id=model_id,
            name=body.name,
            description=body.description,
            query_text=body.query_text,
            query_type=body.query_type,
            created_by=_caller_identity(current_user),
            is_shared=body.is_shared,
        )
        db.add(q)
        await db.commit()
        await db.refresh(q)
        resp = SavedQueryResponse.model_validate(q)
        resp.is_owner = True
        resp.can_edit = True
        return resp


@router.patch(
    "/{query_id}",
    response_model=SavedQueryResponse,
    dependencies=[require_role("viewer")],
)
async def update_saved_query(
    project_id: UUID,
    model_id: UUID,
    query_id: UUID,
    body: SavedQueryUpdate,
    requested: LibraryScope,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> SavedQueryResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        epoch = model.deploy_epoch
        caller_identity = _caller_identity(current_user)
        q, scope, sql = await _load_visible_query(
            db, model=model, query_id=query_id, current_user=current_user,
            requested=requested,
        )
        is_owner = q.created_by == caller_identity
        await _require_owner_or_modeler(db, current_user, project_id, model_id, q)
        updates = body.model_dump(exclude_unset=True, exclude={"dialect"})
        if "query_text" in updates or "query_type" in updates:
            try:
                validate_saved_sql(
                    updates.get("query_text", q.query_text) or "",
                    updates.get("query_type") or q.query_type,
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            if not is_owner:
                sql = await _require_bindable_query(
                    model, current_user, scope,
                    updates.get("query_text", q.query_text), updates.get("query_type", q.query_type),
                )
        if (
            "is_shared" in updates
            and updates["is_shared"] is not None
            and updates["is_shared"] != q.is_shared
            and q.created_by != caller_identity
        ):
            raise HTTPException(
                status_code=403,
                detail="Only the query owner can change sharing",
            )
        await _lock_saved_query_write(db, model_id, epoch)
        q = await _lock_query(db, q)
        for key, val in updates.items():
            if key == "is_shared" and val is None:
                continue
            setattr(q, key, val)
        await db.flush()
        await db.refresh(q)
        resp = SavedQueryResponse.model_validate(q)
        if not is_owner:
            resp.query_text = sql
        resp.is_owner = is_owner
        # The mutation above already passed the owner-or-modeler gate, so the
        # caller can always edit the query they just successfully updated.
        resp.can_edit = True
        await db.commit()
        return resp


@router.delete(
    "/{query_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("viewer")],
)
async def delete_saved_query(
    project_id: UUID,
    model_id: UUID,
    query_id: UUID,
    requested: LibraryScope,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        epoch = model.deploy_epoch
        q, _scope, _sql = await _load_visible_query(
            db, model=model, query_id=query_id, current_user=current_user,
            requested=requested,
        )
        await _require_owner_or_modeler(db, current_user, project_id, model_id, q)
        await _lock_saved_query_write(db, model_id, epoch)
        q = await _lock_query(db, q)
        await db.delete(q)
        await db.commit()
