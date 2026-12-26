"""This process's identity and its proof of life for restart recovery.

Every service process that reconciles interrupted work at start gets a random
identity and holds an exclusive PostgreSQL session advisory lock on it in the
system database, on a dedicated connection, for its whole life. A row of
unfinished work (an agent turn, a scheduler job attempt, a working-table build
or cleanup claim) records the identity of the process working on it. Another
process proves that work abandoned by taking the same lock: it is free exactly
when the owning process has ended, however it ended, and an identity never
comes back, so the proof cannot be overturned later.

The connection is not taken from the ordinary system pool, so it never uses a
slot of ``SYSTEM_DB_POOL_SIZE``, and it is exempt from the idle-session timeout
that closes idle pooled connections: it idles by design. A watchdog probes it
every ``PROCESS_PRESENCE_CHECK_SECONDS``. When the connection is lost the lock
is gone and a starting peer may already be reconciling this process's work, so
the process admits no further owned work (``current_owner`` raises) and ends
itself; its work is then reconciled like any other ended process's.
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from typing import Any, Callable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

logger = logging.getLogger(__name__)

PROCESS_ID = uuid.uuid4()

# EX_SOFTWARE: the Core launcher stops and restarts the unit on any child exit.
EXIT_PRESENCE_LOST = 70


class PresenceLost(RuntimeError):
    """This process no longer holds its presence; it may not own new work."""


def presence_key(process_id: uuid.UUID) -> int:
    from shared.refresh_lock_core import lock_id

    return lock_id(f"core_restart.process:{process_id}")


def _exit_process(process_id: uuid.UUID) -> None:
    logger.critical(
        "Process %s lost its presence connection; stopping so that its "
        "unfinished work is reconciled by the next start", process_id,
    )
    os._exit(EXIT_PRESENCE_LOST)


class ProcessPresence:
    """The presence lock of one process identity on its own connection."""

    def __init__(
        self,
        process_id: uuid.UUID,
        url: str,
        settings: Any,
        on_lost: Callable[[uuid.UUID], None] = _exit_process,
    ) -> None:
        self.process_id = process_id
        self._url = url
        self._settings = settings
        self._on_lost = on_lost
        self._engine: AsyncEngine | None = None
        self._conn: AsyncConnection | None = None
        self._driver: Any = None
        self._task: asyncio.Task | None = None
        self.held = False

    async def start(self) -> None:
        from shared.db.pooling import internal_server_settings

        server_settings = internal_server_settings(self._settings)
        server_settings["idle_session_timeout"] = "0"
        self._engine = create_async_engine(
            self._url, poolclass=NullPool, isolation_level="AUTOCOMMIT",
            connect_args={"server_settings": server_settings},
        )
        try:
            self._conn = await self._engine.connect()
            acquired = await self._conn.scalar(
                text("SELECT pg_try_advisory_lock(:key)"),
                {"key": presence_key(self.process_id)},
            )
            if not acquired:
                raise RuntimeError(f"presence of process {self.process_id} is already held")
            self._driver = (await self._conn.get_raw_connection()).driver_connection
        except BaseException:
            await self._dispose()
            raise
        self.held = True
        self._task = asyncio.get_running_loop().create_task(self._watch())

    def alive(self) -> bool:
        """Whether the presence is held, as far as known without a round trip.

        The driver notices a connection the server closed (a terminated
        backend) as soon as it arrives; a silent network loss waits for
        ``check``.
        """
        is_closed = getattr(self._driver, "is_closed", None)
        if self.held and is_closed is not None and is_closed():
            self._lose()
        return self.held

    async def check(self) -> bool:
        """Probe the connection once; on failure mark the presence lost."""
        if not self.alive():
            return False
        try:
            await asyncio.wait_for(
                self._conn.scalar(text("SELECT 1")),
                timeout=self._settings.PROCESS_PRESENCE_CHECK_SECONDS,
            )
            return True
        except Exception:
            logger.exception("Presence connection of process %s failed", self.process_id)
            self._lose()
            return False

    def _lose(self) -> None:
        if self.held:
            self.held = False
            self._on_lost(self.process_id)

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(self._settings.PROCESS_PRESENCE_CHECK_SECONDS)
            if not await self.check():
                return

    async def close(self) -> None:
        """End the presence, as the end of the process does."""
        was_held, self.held = self.held, False
        if self._task is not None and self._task is not asyncio.current_task():
            self._task.cancel()
        if was_held:
            # Unlock first: a closed connection frees the lock only once its
            # backend has exited, which PostgreSQL does asynchronously.
            try:
                await self._conn.execute(text("SELECT pg_advisory_unlock(:key)"),
                                         {"key": presence_key(self.process_id)})
            except Exception:
                logger.debug("Presence of %s not unlocked; closing frees it",
                             self.process_id, exc_info=True)
        await self._dispose()

    async def _dispose(self) -> None:
        # Best effort: a lost connection may fail to close; disposing the
        # engine still discards it, and its backend has already ended.
        if self._conn is not None:
            try:
                await self._conn.close()
            except Exception:
                logger.debug("Presence connection of %s did not close cleanly",
                             self.process_id, exc_info=True)
        if self._engine is not None:
            await self._engine.dispose()


_current: ProcessPresence | None = None


def current_owner() -> uuid.UUID | None:
    """The identity to record on work this process starts or claims.

    None in a process that has not taken its presence (tools, tests, a service
    that does not reconcile at start): such work is never declared abandoned
    by restart recovery and is left to its ordinary lifecycle.
    """
    if _current is None:
        return None
    if not _current.alive():
        raise PresenceLost(f"process {_current.process_id} lost its presence")
    return _current.process_id


def current_owners() -> list[uuid.UUID] | None:
    """The owner set to record on a row this process creates: itself, or None.

    Agent turns and scheduler job attempts record every process allowed to
    complete them (``owner_process_ids``); the creator is the first.
    """
    owner = current_owner()
    return None if owner is None else [owner]


async def hold(
    *,
    url: str | None = None,
    settings: Any = None,
    on_lost: Callable[[uuid.UUID], None] = _exit_process,
) -> ProcessPresence:
    """Take this process's presence once, before it admits any work."""
    global _current
    if _current is None:
        if settings is None:
            from shared.config.settings import get_settings

            settings = get_settings()
        presence = ProcessPresence(
            PROCESS_ID, url or settings.SYSTEM_DATABASE_URL, settings, on_lost,
        )
        await presence.start()
        _current = presence
    return _current
