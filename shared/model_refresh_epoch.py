"""Model data-freshness epoch (F-017-03 / Bug-7989).

``Model.data_epoch`` is a monotonically increasing counter bumped on every
successful DATA refresh (aggregate full/incremental refresh, pocket refresh,
manual source refresh) and on a committed source update event. The KPI
evaluation and query caches fold it into their keys, so the next request
reads the new epoch, forms a new key, and misses
the pre-refresh entry — on every model-service replica, without a cross-process
event bus (the same cross-replica bound the deployed-version keying already
relies on).

The bump is an ATOMIC in-place SQL increment (``SET data_epoch = data_epoch +
1``) rather than read-modify-write, so two concurrent refresh transactions on the
same model can never lose an increment. Callers invoke it inside the SAME
transaction that commits the refresh's ``last_refreshed_at`` / ``is_stale=False``
so the epoch and the fresh data commit together (the refresh operation and epoch
must be committed in a defined order — F-017-03 recommendation).
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import Model


async def bump_data_epoch(
    db: AsyncSession, model_id: UUID, *, source_update: bool = False,
) -> int | None:
    """Advance cache freshness inside the refresh or source update transaction.

    A source update also advances and returns the generation that its affected
    artifacts need to rebuild. A missing model is a no-op. The model's
    successful-refresh date is maintained separately by
    :func:`stamp_model_data_refreshed`.
    """
    statement = (
        update(Model)
        .where(Model.id == model_id)
        .values(data_epoch=Model.data_epoch + 1)
    )
    if source_update:
        result = await db.execute(
            statement.values(source_update_epoch=Model.source_update_epoch + 1)
            .returning(Model.source_update_epoch)
        )
        return result.scalar_one_or_none()
    await db.execute(statement)
    return None


async def stamp_model_data_refreshed(
    db: AsyncSession, model_ids: Iterable[UUID], sweep_started_at: datetime,
) -> None:
    """Set the data-freshness date of ``model_ids`` to the sweep's start time.

    Bug-9023 / Bug-10250 (owner decision 2026-09-23): the model's
    data-freshness date is the start time of the most recent scheduled
    aggregate refresh sweep that refreshed at least one of its aggregates. It
    is stamped once, when that sweep finishes, never by an individual refresh.
    Every object the sweep refreshed completes after the sweep started, so none
    of them is shown as older than the model data; an object the sweep did not
    refresh is.

    The date never moves backwards (GREATEST ignores the NULL of a model never
    stamped). The caller commits.
    """
    ids = list(dict.fromkeys(model_ids))
    if not ids:
        return
    await db.execute(
        update(Model)
        .where(Model.id.in_(ids))
        .values(
            data_refreshed_at=func.greatest(Model.data_refreshed_at, sweep_started_at),
        )
    )
