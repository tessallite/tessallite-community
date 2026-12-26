"""Bounded transactions for age-based retention, with a time budget per table."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from time import monotonic

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

_CONFIG = json.loads(Path(__file__).with_suffix(".json").read_text())
BUDGET_SECONDS = _CONFIG["budget_seconds"]
BATCH_SIZE = _CONFIG["batch_size"]


async def purge_batches(
    db: AsyncSession, key, eligible, *, batch_size: int = BATCH_SIZE,
    max_batches: int | None = None, limited: list[str] | None = None,
    pre_delete_fn=None, after_delete_fn=None, progress: dict | None = None,
    commit_batches: bool = True, order_by=(), skip_locked: bool = False,
    on_commit=None, budget_seconds: float | None = None,
    statement_timeout_ms: int | None = None,
) -> int:
    """Drain a fixed cutoff. Explicit batch bounds are for callers requesting a slice.

    A scheduler visit accumulates unfinished tables so one busy table cannot
    suppress cleanup of its siblings or make a partial sweep report success.
    """
    if batch_size <= 0:
        return 0
    deadline = monotonic() + (BUDGET_SECONDS if budget_seconds is None else budget_seconds)
    model = key.class_
    candidates = select(key).where(eligible).order_by(*order_by)
    batch = candidates.limit(batch_size).with_for_update(skip_locked=skip_locked)

    async def has_remaining() -> bool:
        # A plain read also sees eligible rows skipped by FOR UPDATE.
        return (await db.execute(candidates.limit(1))).scalars().first() is not None

    total = batches = 0
    remaining = False
    reason = "time limit reached"
    while max_batches is None or batches < max_batches:
        if statement_timeout_ms is not None:
            # Transaction-local, including lock waits. Each commit resets it.
            await db.execute(
                select(func.set_config("statement_timeout", str(statement_timeout_ms), True))
            )
        if monotonic() >= deadline:
            remaining = await has_remaining()
            break
        ids = (await db.execute(batch)).scalars().all()
        if not ids:
            remaining = skip_locked and await has_remaining()
            reason = "rows unavailable"
            break
        if pre_delete_fn:
            await pre_delete_fn(db, ids)
        result = await db.execute(delete(model).where(key.in_(ids), eligible))
        count = result.rowcount
        deleted = count if count is not None and count >= 0 else len(ids)
        batches += 1
        short = len(ids) < batch_size
        expired = not short and monotonic() >= deadline
        if short and skip_locked:
            reason = "rows unavailable"
        if expired or (short and skip_locked):
            remaining = await has_remaining()
        if progress is not None:
            progress["batch_limit_reached"] = remaining
        if after_delete_fn and deleted:
            await after_delete_fn(db, deleted)
        if commit_batches:
            await db.commit()
            if on_commit:
                on_commit(deleted)
        total += deleted
        if progress is not None:
            progress["deleted"] = total
        if expired or short:
            break
    if remaining:
        if progress is not None:
            progress["batch_limit_reached"] = True
        message = f"{model.__tablename__} retention {reason} after {total} deletions"
        logging.getLogger(__name__).warning(message)
        if limited is not None:
            limited.append(message)
    return total
