"""Local task references and capacity for work admitted across an await."""
from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext

from shared.config.settings import get_settings


class TaskAdmission:
    """Reserve before a durable write, then retain the task before leaving.

    Per replica and registry, count admissions and live tasks against
    BACKGROUND_TASK_MAX_ENTRIES. There is no waiting queue or TTL. Completion
    (including cancellation) releases the reference. Restart clears both
    counts. Each caller owns tenant isolation and durable reconciliation.
    """

    def __init__(self, tasks: set[asyncio.Task]) -> None:
        self._tasks = tasks
        self._pending: set[asyncio.Task] = set()
        self._lock = threading.Lock()

    @contextmanager
    def reserve(self) -> Iterator[bool]:
        owner = asyncio.current_task()
        if owner is None:
            raise RuntimeError("A background task needs a running owner")
        with self._lock:
            used = len(self._tasks) + len(self._pending)
            admitted = owner not in self._pending and used < get_settings().BACKGROUND_TASK_MAX_ENTRIES
            if admitted:
                self._pending.add(owner)
        try:
            yield admitted
        finally:
            if admitted:
                with self._lock:
                    self._pending.discard(owner)

    def start(self, coro) -> asyncio.Task:
        """Transfer a reservation to the new task, or admit a direct start."""
        owner = asyncio.current_task()
        with self._lock:
            reserved = owner in self._pending
        with nullcontext(True) if reserved else self.reserve() as admitted:
            if not admitted:
                coro.close()
                raise RuntimeError("Background task capacity reached")
            try:
                task = asyncio.create_task(coro)
            except BaseException:
                coro.close()
                raise
            with self._lock:
                self._pending.remove(owner)
                self._tasks.add(task)
        task.add_done_callback(self._release)
        return task

    def try_start(self, coro, *, on_full: str) -> asyncio.Task | None:
        """Best-effort hints only. Never evict a live task to make room."""
        with self.reserve() as admitted:
            if admitted:
                return self.start(coro)
        coro.close()
        logging.getLogger(__name__).warning("%s", on_full)
        return None

    def _release(self, task: asyncio.Task) -> None:
        with self._lock:
            self._tasks.discard(task)
