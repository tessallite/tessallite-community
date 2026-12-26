"""Query-router recovery of interrupted runtime working-table builds."""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import and_, or_, select

from shared.core_restart import abandoned_owners
from shared.db.runtime import get_runtime_session_factory
from shared.db.runtime_workarea import (
    WorkareaGeneration,
    WorkareaGenerationState,
    retire_workarea_generation,
)


logger = logging.getLogger(__name__)


async def recover(exited_at: datetime | None) -> dict[str, int]:
    """Retire builds and cleanup claims whose owning process has ended.

    Runs at every start, whether or not a Core exit was recorded
    (``exited_at`` is not needed: ownership, not time, decides). A build or
    claim of a live process, on this replica or another, is left alone. A
    build with no recorded owner was written before ownership was recorded
    and is retired here; a cleanup claim with no recorded owner is left to
    the ordinary claim-retry cleanup. Each candidate is retired through the
    lifecycle owner's recovery claim, which re-checks it under the row lock:
    a generation that published, or whose cleanup another process claimed,
    after this selection is left alone, and so is one whose relation is
    still being built (its build holds the row).

    A runtime database that cannot be reached, or a generation that cannot be
    retired, is logged and counted; it never stops the service from starting.
    The scheduler's runtime workarea cleanup retires what is left once its
    build deadline has passed.
    """
    counts = {"workarea_generations": 0, "workarea_cleanup_claims": 0,
              # QueryLog is committed only after execution has an outcome. No
              # durable in-progress query-log row exists in this contract.
              "query_logs_without_outcome": 0, "workarea_failures": 0}
    try:
        building = WorkareaGeneration.state == WorkareaGenerationState.BUILDING.value
        factory = await get_runtime_session_factory()
        async with factory() as db:
            rows = list((await db.execute(
                select(
                    WorkareaGeneration.generation_id, WorkareaGeneration.state,
                    WorkareaGeneration.owner_process_id,
                ).where(or_(
                    building,
                    and_(WorkareaGeneration.owner_process_id.is_not(None),
                         WorkareaGeneration.state == WorkareaGenerationState.EVICTING.value,
                         WorkareaGeneration.cleanup_claimed_at.is_not(None)),
                ))
            )).all())
        ended = await abandoned_owners(owner for _, _, owner in rows)
    except Exception as exc:
        logger.exception("Runtime working-table recovery could not read its candidates: %s", type(exc).__name__)
        counts["workarea_failures"] = 1
        return counts
    for generation_id, state, owner in rows:
        if owner is None:
            admission = {"unowned": True}
        elif owner in ended:
            admission = {"abandoned_by": owner}
        else:
            continue
        try:
            generation = await retire_workarea_generation(
                generation_id, session_factory=factory, **admission,
            )
        except Exception as exc:
            logger.exception("Runtime working table %s was not recovered: %s", generation_id, type(exc).__name__)
            counts["workarea_failures"] += 1
            continue
        if generation.state != WorkareaGenerationState.RETIRED.value:
            # Published or re-claimed since the selection, still being built,
            # or its drop failed and the ordinary cleanup retry owns it now.
            continue
        if state == WorkareaGenerationState.BUILDING.value:
            counts["workarea_generations"] += 1
        else:
            counts["workarea_cleanup_claims"] += 1
    return counts
