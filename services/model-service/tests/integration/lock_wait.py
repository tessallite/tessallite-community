"""Observe real contention instead of sleeping to infer that a task blocked."""
import asyncio

from sqlalchemy import text


async def wait_for_advisory_waiter(holder, task, waiter_pid):
    """Require this backend to wait for an advisory lock owned by ``holder``.

    The deadline is a failure bound, not a mandatory delay. Completion without
    contention fails immediately, including a mutant that omits acquisition.
    PostgreSQL, not task scheduling or elapsed time, supplies the evidence.
    """
    async with asyncio.timeout(5):
        while True:
            assert not task.done(), "Operation completed before an advisory lock wait was observed"
            blocked = (await holder.execute(text("""
                SELECT EXISTS (
                    SELECT 1 FROM pg_locks
                    WHERE pid = :pid AND locktype = 'advisory' AND NOT granted
                      AND pg_backend_pid() = ANY(pg_blocking_pids(:pid))
                )
            """), {"pid": waiter_pid})).scalar_one()
            if blocked:
                assert not task.done(), "Operation completed while its holder still owns the lock"
                return
            await asyncio.sleep(0.01)
