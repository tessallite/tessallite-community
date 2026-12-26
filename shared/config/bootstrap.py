"""Process-local, typed system settings for synchronous and async readers.

The system settings table is authoritative for all replicas. Services load it
at startup, then poll live keys with one system DB read per process per interval.
The gateway loads at startup only. Restart-only keys retain their startup values;
a failed startup load leaves registry defaults in place of the keys not yet loaded.
The resolver consults this snapshot after checking model/project/tenant scope.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING, Any

from shared.config.registry import all_for_level
from shared.config.registry import default_for_key as _registry_default

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


# Each replica rebuilds both maps at startup from system settings and registry
# defaults. At most one value per registered system key per map. No tenant
# data or TTL. Live refresh replaces values and removes cleared overrides.
_SNAPSHOT: dict[str, Any] = {}
# Bug-8108 F3/R2: keys with an EXPLICITLY-stored (non-null) system value.
# ``_SNAPSHOT`` folds the registry default in (so first reads never crash),
# which is exactly what makes an env-var tier unreachable for callers that
# resolve stored-system -> env -> default. This companion map records only
# what the operator actually stored, so those callers can fall through to
# their env tier when nothing is stored.
_EXPLICIT: dict[str, Any] = {}
_LOADED = False
_snapshot_lock = threading.Lock()  # M-07 fix: protect concurrent access


_refresh_lock = asyncio.Lock()
_REFRESH_INTERVAL_SECONDS = 5


async def refresh_system_snapshot(
    *, live_only: bool = False, session: AsyncSession | None = None, service: str | None = None,
) -> None:
    """Read committed values in one statement and publish the snapshot atomically.

    A service passes its name at start. A completed load is then recorded, so
    System Configuration can tell which saved changes still wait for a restart.
    """
    # Lazy imports keep the sync accessors usable in bootstrap tooling.
    from shared.config.resolver import read_system_values, record_settings_load
    from shared.db.session import SystemSessionLocal

    global _LOADED
    definitions = [
        d for d in all_for_level("system")
        # Rate limits apply live in the web services, with a restart banner for
        # the gateway, which does not run this refresh loop.
        if not live_only or not d.restart_required or d.key.startswith("rate_limit.")
    ]
    stored: dict[str, Any] | None
    async with _refresh_lock:
        try:
            if session is None:
                async with SystemSessionLocal() as db:
                    stored = await read_system_values(db, definitions)
            else:
                stored = await read_system_values(session, definitions)
        except Exception:
            if live_only:
                logger.warning("Unable to refresh system settings; keeping last loaded values", exc_info=True)
                return
            # A service that starts without its settings runs on registry
            # defaults. Publish them so the async resolver does not read the
            # table for a restart-only key the sync readers hold at default.
            logger.warning(
                "Unable to load system settings; keeping loaded values and using registry defaults for the rest",
                exc_info=True,
            )
            stored = None

        with _snapshot_lock:
            for definition in definitions:
                key = definition.key
                if stored is None:
                    if key not in _SNAPSHOT:
                        _EXPLICIT.pop(key, None)
                        _SNAPSHOT[key] = _registry_default(key)
                elif key in stored:
                    _EXPLICIT[key] = _SNAPSHOT[key] = stored[key]
                else:
                    _EXPLICIT.pop(key, None)
                    _SNAPSHOT[key] = _registry_default(key)
            _LOADED = True
            loaded = dict(_SNAPSHOT)

    if service is None or stored is None:
        return
    try:
        async with SystemSessionLocal() as db:
            await record_settings_load(db, service, loaded)
    except Exception:
        # The service runs on the values it read; only the pending list is stale.
        logger.warning("Unable to record the settings loaded at start", exc_info=True)


@asynccontextmanager
async def keep_system_snapshot_current() -> AsyncIterator[None]:
    """Run one live-settings reader for the service lifespan."""
    async def poll() -> None:
        while True:
            await asyncio.sleep(_REFRESH_INTERVAL_SECONDS)
            await refresh_system_snapshot(live_only=True)

    task = asyncio.create_task(poll())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def system_snapshot_get(key: str) -> Any:
    """Sync snapshot read.

    Returns the cached value if loaded, otherwise the registry default
    so first reads (e.g. during startup before ``refresh_system_snapshot``
    has run) do not crash. The default fallback also covers a partial
    load scenario where the key was added to the registry after the
    snapshot was taken.
    """
    # M-07 fix: acquire lock for consistent read
    with _snapshot_lock:
        if key in _SNAPSHOT:
            return _SNAPSHOT[key]
    return _registry_default(key)


def system_snapshot_get_explicit(key: str) -> Any:
    """Return the operator's EXPLICITLY-stored system value for *key*, or None.

    Bug-8108 F3/R2: this is the accessor for callers that resolve
    stored-system -> env -> hardcoded-default. Unlike ``system_snapshot_get``
    it never substitutes the registry default, so an absent stored value
    returns ``None`` and the caller can consult its env tier. Prefer
    :func:`resolve_system_env_default_int` over calling this directly.
    """
    with _snapshot_lock:
        return _EXPLICIT.get(key)


def lookup_loaded_system_value(key: str) -> tuple[bool, Any] | None:
    """Return explicit-value presence and value, or None if the key was never loaded."""
    with _snapshot_lock:
        if not _LOADED or key not in _SNAPSHOT:
            return None
        return key in _EXPLICIT, _EXPLICIT.get(key)


def resolve_system_env_default_int(key: str, env_value: Any, default: int) -> int:
    """Three-tier int resolution: explicit stored system value, then a
    validated env/Settings value, then the registry default (falling back to
    *default*).

    Bug-8108 F3/R2. Fixes the shared dead-fallback shape that made env-var
    overrides unreachable for the JDBC portal row-buffer cap and its siblings
    (``gateway.query_byte_ceiling``, ``gateway.query_rate_limit_per_minute``):

    - The explicit tier uses :func:`system_snapshot_get_explicit`, so an ABSENT
      stored value falls through instead of masking the env tier with the
      registry default.
    - A NEGATIVE env value is rejected (treated as absent, NOT as "disabled"),
      so a typo cannot silently switch a security control off. ``0`` is left
      intact as the callers' documented "disabled" sentinel.
    - The final tier is the registry default (identical to what
      ``system_snapshot_get`` returned before this fix when nothing was
      stored), with *default* as the ultimate constant net.
    """
    explicit = system_snapshot_get_explicit(key)
    if explicit is not None:
        try:
            return int(explicit)
        except (TypeError, ValueError):
            pass
    if env_value is not None:
        try:
            env_int = int(env_value)
        except (TypeError, ValueError):
            env_int = None
        if env_int is not None and env_int >= 0:
            return env_int
    reg = _registry_default(key)
    if reg is not None:
        try:
            return int(reg)
        except (TypeError, ValueError):
            pass
    return default


def update_snapshot(key: str, value: Any) -> None:
    """Override a process snapshot value in tests."""
    # M-07 fix: acquire lock for write
    with _snapshot_lock:
        _SNAPSHOT[key] = value
        # Bug-8108 F3/R2: keep the explicit map in step with hot writes/deletes
        # between full refreshes. A non-null write is an explicit value; a null
        # (delete-to-fall-through) removes the explicit marker.
        if value is None:
            _EXPLICIT.pop(key, None)
        else:
            _EXPLICIT[key] = value


def is_loaded() -> bool:
    with _snapshot_lock:
        return _LOADED


def clear_snapshot() -> None:
    """Test-only helper."""
    global _LOADED
    with _snapshot_lock:
        _SNAPSHOT.clear()
        _EXPLICIT.clear()
        _LOADED = False
