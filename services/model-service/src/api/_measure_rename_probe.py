"""Check a measure rename against dependent definitions outside publication locks."""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.artifact_build_binding import binding_from_model
from shared.auth import authority_fence
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import Model, ModelVersion, UserAccessBinding
from shared.model_snapshot.serialiser import snapshot_governance
from src.api._measure_rename_publication import MeasureRenameCheck


def _changed_during_binding() -> HTTPException:
    return HTTPException(status_code=409, detail=(
        "The model or its access policies changed while publication was being "
        "checked. Retry publication."
    ))


async def _entitlement_definitions(db: AsyncSession, model: Model) -> frozenset[tuple]:
    """Capture resolver inputs only; the persona owner still judges the grant."""
    return frozenset(tuple(row) for row in (await db.execute(select(
        UserAccessBinding.user_identity, UserAccessBinding.role,
        UserAccessBinding.project_id, UserAccessBinding.model_id,
    ).where(
        UserAccessBinding.project_id == model.project_id,
        or_(UserAccessBinding.model_id.is_(None), UserAccessBinding.model_id == model.id),
    ))).all())


async def probe_measure_rename(
    db: AsyncSession, model: Model, selected_version: ModelVersion, rename_check: MeasureRenameCheck | None, *,
    tenant_id: str, system_db: AsyncSession | None = None, latest: bool = False,
) -> None:
    """Called under the definition lock, before any publication write.

    Capture, release the lock, call the query router, reacquire and re-read. A
    changed definition or policy yields 409, never a stale verdict. Without a
    renamed measure that something depends on, publication calls no service here:
    recorded queries are optimiser demand, which the optimizer sweep judges
    against the deployed model.
    """
    if rename_check is None or not rename_check.before.queries:
        return
    binding = binding_from_model(model)
    live = await snapshot_governance(model.id, db)
    model_id, version_id, project_id = model.id, selected_version.id, model.project_id
    selected_snapshot = selected_version.snapshot_json
    entitlement_definitions = await _entitlement_definitions(db, model)
    # There are no writes yet. Release the advisory lock and request connection
    # before the first HTTP call; no publication row lock has been taken.
    await db.commit()
    await rename_check.probe(tenant_id, live)
    admitted_callers = rename_check.callers
    # Account writers hold only their own account exclusively, so the final
    # recheck holds each admitted tenant account shared until commit.
    authority_db = await authority_fence.acquire_authority_fence(
        db, tenant_id=tenant_id, exclusive=False, system_db=system_db, project_id=project_id,
        system_admin=any(caller.kind == "user" and caller.role == "system_admin"
                         and caller.tenant_id == "__system__" for caller in admitted_callers.values()),
        accounts=sorted({caller.email for caller in admitted_callers.values()
                         if caller.kind == "user" and caller.tenant_id == tenant_id and caller.email}),
    )
    await acquire_model_definition_lock(db, model_id)
    # The read-only commits retain ORM state in production. Rechecking policy
    # must read rows again even when an earlier read left one in the identity map.
    db.expire_all()
    if await db.get(Model, model_id, populate_existing=True) is None:
        raise _changed_during_binding()
    current = (await db.execute(select(ModelVersion).where(
        ModelVersion.model_id == model_id, ModelVersion.id == version_id,
    ).execution_options(populate_existing=True))).scalar_one_or_none()
    if (binding_from_model(model) != binding or current is None
            or current.snapshot_json != selected_snapshot
            or await _entitlement_definitions(db, model) != entitlement_definitions):
        raise _changed_during_binding()
    if latest:
        latest_id = (await db.execute(select(ModelVersion.id).where(
            ModelVersion.model_id == model_id, ModelVersion.snapshot_unavailable.is_distinct_from(True),
        ).order_by(ModelVersion.version_number.desc()).limit(1))).scalar_one_or_none()
        if latest_id != version_id:
            raise _changed_during_binding()
    current_governance = await snapshot_governance(model_id, db)
    if live != current_governance:
        raise _changed_during_binding()
    # Account changes do not take the model-definition lock. Re-read through
    # the session owner after the remote probe, just like project grants above.
    for caller in admitted_callers.values():
        try:
            await caller.resolve_user(db=db, system_db=authority_db)
        except HTTPException as exc:
            if exc.status_code not in {401, 403}:
                raise
            raise _changed_during_binding() from exc
        except ValueError as exc:
            raise _changed_during_binding() from exc
