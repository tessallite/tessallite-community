"""Auto-derived per-model context fields (Phase Agent-B4.6).

Two fields on `project_agent_model_contexts` are computed from the
deployed model, not hand-edited:

  - calendar_aliases:   shape of any calendar table the model joins
  - dimension_aliases:  ModelAliasMap pairs already authored against the
                        model's dimensions (alias -> canonical name)

On deploy and undeploy, model-service versions.py schedules a refresh
through agent-service for projects that allow the model. Prompt assembly
reads aliases directly from the deployed snapshot.

Aggregates are not part of the model: they only make a query faster, so the
derived context holds no aggregate inventory (Bug-11070 removed the column).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import (
    Model,
    ProjectAgentModel,
    ProjectAgentModelContext,
)

logger = logging.getLogger(__name__)


def _calendar_aliases(snapshot: dict) -> list[dict[str, Any]]:
    """Calendar shape from the deployed model's source and table links."""
    tables = [r for r in snapshot.get("tables") or [] if isinstance(r, dict)]
    explicit = {str(r.get("calendar_table_id")) for r in tables if r.get("calendar_table_id")}
    sources = {str(r.get("source_id")) for r in tables if r.get("source_id")}
    fields = (
        "table_name", "dialect", "date_column", "year_column", "half_column",
        "quarter_column", "month_column", "week_column", "day_column",
    )
    return [
        {field: cal.get(field) for field in fields}
        for cal in snapshot.get("calendar_tables") or []
        if isinstance(cal, dict)
        and (str(cal.get("id")) in explicit or str(cal.get("data_source_id")) in sources)
    ]


def _dimension_aliases(snapshot: dict) -> list[dict[str, Any]]:
    """Published alias map and base dimensions for the planner."""
    dimensions = [r for r in snapshot.get("dimensions") or []
                  if isinstance(r, dict) and r.get("name") and not r.get("is_invalid")]
    names = {d["name"] for d in dimensions}
    alias_map = (snapshot.get("model_alias_map") or {}).get("alias_map") or {}
    out = [
        {"alias": phrase, "canonical": canonical}
        for phrase, canonical in alias_map.items() if canonical in names
    ]
    out.extend({"alias": name, "canonical": name, "is_base": True} for name in sorted(names))
    return out


async def derive_model_context(
    db: AsyncSession,
    project_id: UUID,
    model_id: UUID,
    persist: bool = True,
) -> ProjectAgentModelContext | None:
    """Recompute the auto-derived fields. Returns the upserted row.

    Bug-10070 — the row is CREATED when the (project, model) pair is
    allow-listed and no context row exists yet. Before this fix a row only
    came into being when a modeller saved the model-context dialog, so an
    allow-listed model that nobody had opened in that dialog never got its
    calendar / alias context derived: the post-publish refresh
    hook and refresh-all found nothing to write into and the planner ran
    with the "operational context unavailable" note on every turn.

    Returns None only when the pair is not allow-listed (nothing for the
    agent to ground in, so there is no context to derive)."""
    record = await db.get(ProjectAgentModelContext, (project_id, model_id))
    if record is None:
        allow_row = await db.get(ProjectAgentModel, (project_id, model_id))
        if allow_row is None:
            logger.warning(
                "No ProjectAgentModelContext row for project_id=%s model_id=%s "
                "and the model is not allow-listed — derivation skipped; the "
                "planner will operate with empty calendar/alias "
                "context for this model.",
                project_id,
                model_id,
            )
            return None
        record = ProjectAgentModelContext(project_id=project_id, model_id=model_id)
        db.add(record)
        logger.info(
            "Created ProjectAgentModelContext row for allow-listed "
            "project_id=%s model_id=%s before derivation.",
            project_id,
            model_id,
        )

    from shared.deploy_resolver_core import load_deployed_snapshot
    from src.prompt.deployed_catalogue import CatalogueSnapshotInvalidError

    model = await db.get(Model, model_id)
    try:
        snapshot = await load_deployed_snapshot(
            db, model, family="model fields", error_cls=CatalogueSnapshotInvalidError,
        ) if model is not None else None
    except CatalogueSnapshotInvalidError:
        snapshot = None
    if snapshot is None:
        record.calendar_aliases = []
        record.dimension_aliases = []
    else:
        record.calendar_aliases = _calendar_aliases(snapshot)
        record.dimension_aliases = _dimension_aliases(snapshot)
    record.derived_at = datetime.now(timezone.utc)
    if persist:
        await db.commit()
        await db.refresh(record)
    return record


async def derive_all_for_project(
    db: AsyncSession, project_id: UUID
) -> list[ProjectAgentModelContext]:
    """Refresh the context of every allow-listed model in this project.

    Bug-10070 — iterates the allow-list, not the existing context rows, so
    a model allow-listed without a context row is created and derived too.
    Context rows that outlive their allow-list entry are left untouched."""
    allow_rows = await db.execute(
        select(ProjectAgentModel.model_id).where(
            ProjectAgentModel.project_id == project_id,
        )
    )
    out: list[ProjectAgentModelContext] = []
    for model_id in allow_rows.scalars().all():
        refreshed = await derive_model_context(
            db, project_id, model_id, persist=False
        )
        if refreshed is not None:
            out.append(refreshed)
    await db.commit()
    return out
