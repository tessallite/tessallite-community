"""Backwards-compatible re-export of the canonical cascade-delete path.

The implementation moved to ``shared/model_snapshot/cascade_delete.py``
(F-020-06) so the project import rehydrator can reuse the same hardened
bottom-up delete. Existing model-service imports keep working via this shim.
"""
from __future__ import annotations

from shared.model_snapshot.cascade_delete import (  # noqa: F401
    delete_model_cascade,
    delete_project_cascade,
    is_retryable_delete_conflict,
)

__all__ = ["delete_model_cascade", "delete_project_cascade", "is_retryable_delete_conflict"]


async def models_reading_sources_of(db, model_ids) -> set:
    """Models outside *model_ids* with a table on their sources or calendars."""
    from sqlalchemy import or_, select

    from shared.db.models import CalendarTable, DataSource, ModelTable

    sources = select(DataSource.id).where(DataSource.model_id.in_(model_ids))
    return set((await db.execute(select(ModelTable.model_id).where(
        ModelTable.model_id.not_in(model_ids),
        or_(
            ModelTable.source_id.in_(sources),
            ModelTable.calendar_table_id.in_(
                select(CalendarTable.id).where(CalendarTable.data_source_id.in_(sources))
            ),
        ),
    ).distinct())).scalars().all())


async def recheck_referring_models(db, model_ids) -> None:
    """Record in each referring model's health what the committed delete broke."""
    import logging

    from shared.semantic.model_validator import revalidate_model
    from src.api._model_lock import acquire_model_definition_lock

    for model_id in sorted(model_ids, key=str):
        try:
            await acquire_model_definition_lock(db, model_id)
            await revalidate_model(model_id, db, aggregates=False)
            await db.commit()
        except Exception:
            # The delete is committed; Re-check in Model Health repeats this pass.
            await db.rollback()
            logging.getLogger(__name__).exception("Health re-check failed for referring model %s", model_id)


async def finish_delete(
    db, tenant_id, manual_cleanup, *, model_id=None, project_id=None, referring_model_ids=(),
):
    """After commit, report any table whose removal could not be confirmed."""
    import logging

    from fastapi import Response
    from fastapi.responses import JSONResponse
    from sqlalchemy import select

    from shared.db.models import PhysicalCleanupTask
    from shared.physical_cleanup import attempt_scheduled_physical_cleanup
    from src.api.versions import _evict_query_router_cache, _notify_agent_service_refresh_derived
    from src.kpi_cache import get_kpi_cache

    info = getattr(db, "info", None)
    deleted = info.pop("deleted_model_tables", {}) if isinstance(info, dict) else {}
    if model_id is not None:
        deleted.setdefault(model_id, {})
    for mid in deleted:
        get_kpi_cache().invalidate_model(mid)
        try:
            await _evict_query_router_cache(mid, tenant_id)
        except Exception:
            logging.getLogger(__name__).exception("Router eviction failed for deleted model %s", mid)
    await recheck_referring_models(db, referring_model_ids)
    if project_id is not None:
        try:
            await _notify_agent_service_refresh_derived(tenant_id, [project_id])
        except Exception:
            logging.getLogger(__name__).exception("Agent context refresh failed for project %s", project_id)

    remaining = [
        f"{row['target_schema']}.{row['physical_table_name']}"
        if row.get("target_schema") else row["physical_table_name"]
        for records in manual_cleanup.values() for row in records
    ]
    scheduled = {key: table for tables in deleted.values() for key, table in tables.items()}
    await attempt_scheduled_physical_cleanup(db)
    if scheduled:
        try:
            removed = await db.scalars(select(PhysicalCleanupTask.id).where(
                PhysicalCleanupTask.id.in_(scheduled.keys()),
                PhysicalCleanupTask.status == "succeeded",
            ))
            for key in removed:
                scheduled.pop(key, None)
        except Exception:
            logging.getLogger(__name__).exception("Could not confirm physical cleanup")
    if remaining or scheduled:
        return JSONResponse({"manual_cleanup": remaining, "cleanup_unconfirmed": list(scheduled.values())})
    return Response(status_code=204)
