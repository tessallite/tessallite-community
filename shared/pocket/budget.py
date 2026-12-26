"""The pocket storage budget: one owner for its resolution and its usage.

Bug-7005 / Bug-8112. The model's ``pocket_size_budget_bytes`` overrides the
project's; NULL on the model inherits the project's; both NULL is unlimited.
Usage is the stored size of the model's live pockets (``retired_at IS NULL``;
the eviction janitor stamps ``retired_at`` and never a status, F-005-07).
Manual create (model-service), optimizer auto-create and pocket refresh read
both from here.
"""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import and_, case, func, select

from shared.db.models import PocketDefinition, Project


class PocketBudgetExceededError(ValueError):
    """A pocket would push the model's live pocket storage over its budget:
    refused at create (optimizer) or after a refresh (build evicted, run
    failed)."""


POCKET_USAGE_UNKNOWN_REASON = (
    "Pocket storage usage is unknown. Wait for measured sizes before building "
    "or refreshing with a finite pocket storage budget."
)


class PocketBudgetUsageUnknownError(PocketBudgetExceededError):
    """Finite-budget admission waits until every live physical size is known."""


def require_measured_usage(usage: int | None) -> int:
    if usage is None:
        raise PocketBudgetUsageUnknownError(POCKET_USAGE_UNKNOWN_REASON)
    return usage


async def resolve_effective_budget(model: Any, db: Any) -> Optional[int]:
    """The effective pocket budget in bytes for *model*, or None (unlimited)."""
    if getattr(model, "pocket_size_budget_bytes", None) is not None:
        return int(model.pocket_size_budget_bytes)
    project = await db.get(Project, model.project_id)
    if project is not None and project.pocket_size_budget_bytes is not None:
        return int(project.pocket_size_budget_bytes)
    return None


async def current_pocket_usage(
    model_id: Any, db: Any, *, exclude_pocket_id: Any = None,
) -> int | None:
    """Live stored bytes, or None when a physical pocket's size is unknown.

    The runtime target_schema is set by materialisation and cleared after a
    confirmed physical drop. An unbuilt definition has no runtime location and
    consumes no storage. A refresh may exclude its own replaced copy.

    A live pocket stored without a size is measured on its target (metadata
    only, nothing is written): sizes are otherwise recorded only by a build,
    and a finite budget refuses builds while usage is unknown (Bug-11384,
    owner decision Bug-11312.b). Usage stays unknown only when the target
    cannot report the size.
    """
    unknown_count = func.count().filter(and_(
        PocketDefinition.target_schema.is_not(None),
        PocketDefinition.storage_bytes.is_(None),
    ))
    statement = select(case(
        (unknown_count > 0, None),
        else_=func.coalesce(func.sum(PocketDefinition.storage_bytes), 0),
    )).where(
        PocketDefinition.model_id == model_id,
        PocketDefinition.retired_at.is_(None),
    )
    if exclude_pocket_id is not None:
        statement = statement.where(PocketDefinition.id != exclude_pocket_id)
    usage = (await db.execute(statement)).scalar_one()
    if usage is not None:
        return int(usage)
    return await _usage_with_measured_sizes(model_id, db, exclude_pocket_id)


async def _usage_with_measured_sizes(
    model_id: Any, db: Any, exclude_pocket_id: Any,
) -> int | None:
    from shared.pocket.refresh import resolve_pocket_physical_table
    from shared.source_executor import table_storage_bytes

    statement = select(PocketDefinition).where(
        PocketDefinition.model_id == model_id,
        PocketDefinition.retired_at.is_(None),
        PocketDefinition.target_schema.is_not(None),
    )
    if exclude_pocket_id is not None:
        statement = statement.where(PocketDefinition.id != exclude_pocket_id)
    total = 0
    for pocket in (await db.execute(statement)).scalars().all():
        size = pocket.storage_bytes
        if size is None:
            resolved = await resolve_pocket_physical_table(pocket, db)
            if resolved is None:
                return None
            conn, connector, schema, dotted = resolved
            parts = dotted.split(".")
            size = await table_storage_bytes(
                conn, schema, parts[-1],
                bq_project=parts[0] if connector == "bigquery" and len(parts) == 3 else None,
                tenant_session=db,
            )
            if size is None:
                return None
        total += int(size)
    return total
