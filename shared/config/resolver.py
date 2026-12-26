"""Setting resolver — read/write API with strict precedence.

Precedence (per C-2 in docs/archive/archive_config-revamp-questions.md):

    model_settings  ->  project_settings  ->  tenant_settings
    ->  system_settings  ->  registry default

Lower level wins when present; a stored ``None`` means "explicitly unset,
fall through". Loaded system values come from the service snapshot. Other
reads are cached in-process for 30 seconds with invalidation on writes.

Scoping rules
-------------
- ``get_setting("ai_scheduler.cron", model_id=...)`` walks all four levels.
- ``get_setting("agg_target.default_schema", project_id=...)`` walks
  project -> tenant -> system -> default.
- ``get_setting("rate_limit.per_minute")`` walks system -> default only.
- A scope identifier (model_id, project_id, tenant_id) is OPTIONAL even
  for keys defined at that level — callers may not always have one
  (e.g. system bootstrap reads). Missing scopes are silently skipped.

Writes
------
``set_setting`` writes at exactly one level. The level is inferred from
which scope id was provided (model > project > tenant > system).
"""
from __future__ import annotations

import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from threading import Lock
from typing import Any, Optional

from sqlalchemy import delete, func, or_, select, type_coerce
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.config import bootstrap
from shared.config.registry import (
    REGISTRY,
    SettingDef,
    coerce,
    default_for_key as _default_for_key,
    get_def,
    has_key,
    restart_services,
    surfaced_for_level,
    validate,
)
from shared.config.settings import get_settings
from shared.db.models import (
    ModelSetting,
    ProjectSetting,
    SystemSetting,
    SystemSettingsLoad,
    TenantSetting,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# In-process cache
# ---------------------------------------------------------------------------
_CACHE_TTL_SECONDS = 30


class _ScopeCache:
    """Per-process FIFO of settings from the database, keyed by scope and key.

    Local writes invalidate entries. Replicas refresh after the TTL and a
    restart drops all entries. Expired entries are reclaimed on insertion.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._store: OrderedDict[tuple[str, str, str], tuple[float, Any]] = OrderedDict()

    def get(self, kind: str, scope_id: str, key: str) -> tuple[bool, Any]:
        with self._lock:
            entry = self._store.get((kind, scope_id, key))
            if entry is None:
                return False, None
            expires, value = entry
            if expires <= time.monotonic():
                self._store.pop((kind, scope_id, key), None)
                return False, None
            return True, value

    def put(self, kind: str, scope_id: str, key: str, value: Any) -> None:
        with self._lock:
            limit = get_settings().SETTINGS_CACHE_MAX_ENTRIES
            now = time.monotonic()
            # Equal TTLs keep expiry in insertion order, including overwrites.
            identity = (kind, scope_id, key)
            self._store.pop(identity, None)
            while self._store:
                expires, _ = next(iter(self._store.values()))
                if expires > now and len(self._store) < limit:
                    break
                self._store.popitem(last=False)
            self._store[identity] = (now + _CACHE_TTL_SECONDS, value)

    def invalidate(self, kind: str, scope_id: str, key: str) -> None:
        with self._lock:
            self._store.pop((kind, scope_id, key), None)

    def invalidate_key_everywhere(self, key: str) -> None:
        with self._lock:
            for k in list(self._store.keys()):
                if k[2] == key:
                    self._store.pop(k, None)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


_cache = _ScopeCache()


def clear_cache() -> None:
    """Drop TTL-cached scope lookups."""
    _cache.clear()


# ---------------------------------------------------------------------------
# Internal table reads
# ---------------------------------------------------------------------------

def _system_values(keys: list[str], *columns):
    """Select the operator's values, without rows that only repeat a default.

    A retired seed script stored every registry default as an explicit row,
    which hid the environment tier. Rows it wrote (by author) count only when
    they differ from the default. Rows of other or unknown authors always count.
    """
    seeded: dict[str, Any] = {key: _default_for_key(key) for key in keys}
    if "xmla.datasource_url_fallback" in seeded:
        # The default that script stored, since retired.
        seeded["xmla.datasource_url_fallback"] = "http://localhost:8080/api/v1/xmla/"
    defaults = type_coerce(seeded, SystemSetting.value_json.type)
    return select(*columns).where(
        SystemSetting.key.in_(keys),
        or_(
            SystemSetting.updated_by.is_(None),
            SystemSetting.updated_by.not_in(("bootstrap", "seeder")),
            SystemSetting.value_json.is_distinct_from(func.jsonb_extract_path(defaults, SystemSetting.key)),
        ),
    )


async def read_system_values(
    session: AsyncSession, definitions: list[SettingDef],
) -> dict[str, Any]:
    """Read explicit, typed system values together, bypassing the resolver cache."""
    by_key = {d.key: d for d in definitions}
    rows = await session.execute(
        _system_values(list(by_key), SystemSetting.key, SystemSetting.value_json)
    )
    values = {}
    for key, raw in rows:
        if raw is None:
            continue
        definition = by_key[key]
        try:
            # Validate older stored schedules before the service constructs
            # its startup timetable. A malformed row falls through to default.
            if definition.section == "Scheduling":
                validate(raw, definition)
            values[key] = coerce(raw, definition)
        except (TypeError, ValueError, OverflowError):
            logger.error("Invalid stored system setting %s; using registry default", key)
    return values


async def _read_system(session: AsyncSession, key: str) -> tuple[bool, Any]:
    snapshot = bootstrap.lookup_loaded_system_value(key)
    if snapshot is not None:
        return snapshot

    cached, value = _cache.get("system", "_", key)
    if cached:
        return value is not _SENTINEL, value if value is not _SENTINEL else None

    try:
        row = await session.execute(
            _system_values([key], SystemSetting.value_json)
        )
    except Exception:
        snapshot = bootstrap.lookup_loaded_system_value(key)
        if snapshot is not None:
            return snapshot
        raise

    # A refresh can finish while the fallback read is in flight. Prefer the
    # newly published snapshot to the earlier result, including an unset value.
    snapshot = bootstrap.lookup_loaded_system_value(key)
    if snapshot is not None:
        return snapshot
    val = row.scalar_one_or_none()
    if val is None:
        _cache.put("system", "_", key, _SENTINEL)
        return False, None
    _cache.put("system", "_", key, val)
    return True, val


async def _read_tenant(
    session: AsyncSession, key: str, tenant_id: str = "",
) -> tuple[bool, Any]:
    scope = tenant_id or "_uncached_"
    if tenant_id:
        cached, value = _cache.get("tenant", scope, key)
        if cached:
            return value is not _SENTINEL, value if value is not _SENTINEL else None

    row = await session.execute(
        select(TenantSetting.value_json).where(TenantSetting.key == key)
    )
    val = row.scalar_one_or_none()
    if val is None:
        if tenant_id:
            _cache.put("tenant", scope, key, _SENTINEL)
        return False, None
    if tenant_id:
        _cache.put("tenant", scope, key, val)
    return True, val


async def _read_project(
    session: AsyncSession, project_id: uuid.UUID, key: str
) -> tuple[bool, Any]:
    cached, value = _cache.get("project", str(project_id), key)
    if cached:
        return value is not _SENTINEL, value if value is not _SENTINEL else None

    row = await session.execute(
        select(ProjectSetting.value_json).where(
            ProjectSetting.project_id == project_id,
            ProjectSetting.key == key,
        )
    )
    val = row.scalar_one_or_none()
    if val is None:
        _cache.put("project", str(project_id), key, _SENTINEL)
        return False, None
    _cache.put("project", str(project_id), key, val)
    return True, val


async def _read_model(
    session: AsyncSession, model_id: uuid.UUID, key: str
) -> tuple[bool, Any]:
    cached, value = _cache.get("model", str(model_id), key)
    if cached:
        return value is not _SENTINEL, value if value is not _SENTINEL else None

    row = await session.execute(
        select(ModelSetting.value_json).where(
            ModelSetting.model_id == model_id,
            ModelSetting.key == key,
        )
    )
    val = row.scalar_one_or_none()
    if val is None:
        _cache.put("model", str(model_id), key, _SENTINEL)
        return False, None
    _cache.put("model", str(model_id), key, val)
    return True, val


# Sentinel used to remember "we looked, found nothing" so we don't re-query.
_SENTINEL = object()


# ---------------------------------------------------------------------------
# Public read API
# ---------------------------------------------------------------------------

async def get_setting(
    key: str,
    *,
    system_session: Optional[AsyncSession] = None,
    tenant_session: Optional[AsyncSession] = None,
    tenant_id: Optional[str] = None,
    model_id: Optional[uuid.UUID] = None,
    project_id: Optional[uuid.UUID] = None,
) -> Any:
    """Resolve ``key`` walking model -> project -> tenant -> system -> default.

    The caller passes whichever sessions and ids are in scope. A null
    (None / JSON null) at any level is treated as "fall through".

    ``tenant_id`` is used as the cache scope for tenant-level settings. When
    omitted the function tries ``tenant_session.info["tenant_id"]`` (set
    automatically by ``get_tenant_db`` / ``get_tenant_session_factory``).
    An explicit empty ID bypasses the cache for reads that need the latest
    durable policy. The cache is also bypassed when no tenant ID is available.
    """
    definition = _find_def_for_key(key)

    if tenant_id is None and tenant_session is not None:
        tenant_id = getattr(tenant_session, "info", {}).get("tenant_id")

    if model_id is not None and tenant_session is not None and has_key(key, "model"):
        present, val = await _read_model(tenant_session, model_id, key)
        if present and val is not None:
            return coerce(val, definition)

    if project_id is not None and tenant_session is not None and has_key(key, "project"):
        present, val = await _read_project(tenant_session, project_id, key)
        if present and val is not None:
            return coerce(val, definition)

    if tenant_session is not None and has_key(key, "tenant"):
        present, val = await _read_tenant(tenant_session, key, tenant_id=tenant_id or "")
        if present and val is not None:
            return coerce(val, definition)

    if system_session is not None and has_key(key, "system"):
        present, val = await _read_system(system_session, key)
        if present and val is not None:
            return coerce(val, definition)

    return _default_for_key(key)


async def get_setting_model_or_system(
    key: str, *, tenant_session: AsyncSession, model_id: uuid.UUID,
) -> Any:
    """The model's own value for *key*, else the system value from the
    in-memory system snapshot (else the registry default).

    For a key defined at the model and system levels, read on a path that
    has no system-database session: ``get_setting`` without one never
    reaches the system level.
    """
    value = await get_setting_model_explicit(
        key, tenant_session=tenant_session, model_id=model_id,
    )
    if value is not None:
        return value
    return bootstrap.system_snapshot_get(key)


async def get_setting_model_explicit(
    key: str, *, tenant_session: AsyncSession, model_id: uuid.UUID,
) -> Any:
    """Return the value stored for *key* on the model, or ``None``.

    Never a default and never another level. For a caller that owns the
    level below itself: the query dispatcher takes the model's own statement
    timeout from here and the system-wide one from the in-memory snapshot, so
    it needs no system-database session on the query path.
    """
    if not has_key(key, "model"):
        return None
    present, val = await _read_model(tenant_session, model_id, key)
    if present and val is not None:
        return coerce(val, _find_def_for_key(key))
    return None


async def get_settings_bulk(
    keys: list[str],
    *,
    system_session: Optional[AsyncSession] = None,
    tenant_session: Optional[AsyncSession] = None,
    tenant_id: Optional[str] = None,
    model_id: Optional[uuid.UUID] = None,
    project_id: Optional[uuid.UUID] = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in keys:
        out[k] = await get_setting(
            k,
            system_session=system_session,
            tenant_session=tenant_session,
            tenant_id=tenant_id,
            model_id=model_id,
            project_id=project_id,
        )
    return out


# ---------------------------------------------------------------------------
# Public write API
# ---------------------------------------------------------------------------

async def set_setting(
    key: str,
    value: Any,
    *,
    actor: str,
    system_session: Optional[AsyncSession] = None,
    tenant_session: Optional[AsyncSession] = None,
    tenant_id: Optional[str] = None,
    model_id: Optional[uuid.UUID] = None,
    project_id: Optional[uuid.UUID] = None,
    tenant_scope: bool = False,
    audit_change: Callable[[Any, Any], Awaitable[None]] | None = None,
) -> None:
    """Write ``value`` to exactly one level.

    Level is inferred from which scope is provided. Pass ``tenant_scope=True``
    for tenant-level writes (no scope id needed because the per-tenant DB
    is implicit). Validates against the registry first. If supplied, the audit
    writer receives the previous and new stored values under the setting row's
    lock. It writes in the same session, before the setting transaction commits.
    """
    if model_id is not None:
        level = "model"
    elif project_id is not None:
        level = "project"
    elif tenant_scope:
        level = "tenant"
    elif system_session is not None:
        level = "system"
    else:
        raise ValueError("set_setting requires a scope (model/project/tenant/system)")

    definition = get_def(key, level)
    validate(value, definition)
    coerced = coerce(value, definition)
    identity: dict[str, Any] = {"key": key}

    if level == "model":
        table, session, scope = ModelSetting, tenant_session, str(model_id)
        identity["model_id"] = model_id
    elif level == "project":
        table, session, scope = ProjectSetting, tenant_session, str(project_id)
        identity["project_id"] = project_id
    elif level == "tenant":
        table, session, scope = TenantSetting, tenant_session, tenant_id or None
    else:
        table, session, scope = SystemSetting, system_session, "_"

    assert session is not None
    previous = None
    if audit_change is not None:
        # Ensure the row exists so first writes serialize as well as updates.
        # A failed audit rolls this placeholder back with the mutation.
        insert_empty = pg_insert(table).values(**identity, value_json=None)
        await session.execute(insert_empty.on_conflict_do_nothing(index_elements=list(identity)))
        previous = await session.scalar(
            select(table.value_json).where(
                *(getattr(table, column) == value for column, value in identity.items())
            ).with_for_update()
        )
    statement = pg_insert(table).values(**identity, value_json=coerced, updated_by=actor)
    await session.execute(statement.on_conflict_do_update(
        index_elements=list(identity),
        set_={"value_json": coerced, "updated_by": actor, "updated_at": func.now()},
    ))
    if audit_change is not None:
        await audit_change(previous, coerced)
    await session.commit()
    if scope is None:
        _cache.invalidate_key_everywhere(key)
    else:
        _cache.invalidate(level, scope, key)


async def delete_setting(
    key: str,
    *,
    actor: str,
    system_session: Optional[AsyncSession] = None,
    tenant_session: Optional[AsyncSession] = None,
    tenant_id: Optional[str] = None,
    model_id: Optional[uuid.UUID] = None,
    project_id: Optional[uuid.UUID] = None,
    tenant_scope: bool = False,
) -> None:
    """Remove a row at the specified level so the resolver falls back upward."""
    if model_id is not None:
        assert tenant_session is not None
        await tenant_session.execute(
            delete(ModelSetting).where(
                ModelSetting.model_id == model_id, ModelSetting.key == key
            )
        )
        await tenant_session.commit()
        _cache.invalidate("model", str(model_id), key)
    elif project_id is not None:
        assert tenant_session is not None
        await tenant_session.execute(
            delete(ProjectSetting).where(
                ProjectSetting.project_id == project_id, ProjectSetting.key == key
            )
        )
        await tenant_session.commit()
        _cache.invalidate("project", str(project_id), key)
    elif tenant_scope:
        assert tenant_session is not None
        await tenant_session.execute(
            delete(TenantSetting).where(TenantSetting.key == key)
        )
        await tenant_session.commit()
        if tenant_id:
            _cache.invalidate("tenant", tenant_id, key)
        else:
            _cache.invalidate_key_everywhere(key)
    else:
        assert system_session is not None
        await system_session.execute(
            delete(SystemSetting).where(SystemSetting.key == key)
        )
        await system_session.commit()
        _cache.invalidate("system", "_", key)


async def record_settings_load(
    session: AsyncSession, service: str, values: dict[str, Any],
) -> None:
    """Keep the restart-only values *service* runs on from this start."""
    row = {
        "values_json": {
            d.key: values[d.key] for d in surfaced_for_level("system")
            if d.restart_required and service in restart_services(d.key)
        },
        "loaded_at": func.now(),
    }
    statement = pg_insert(SystemSettingsLoad).values(service=service, **row)
    await session.execute(statement.on_conflict_do_update(index_elements=["service"], set_=row))
    await session.commit()


async def list_pending_restart(
    system_session: AsyncSession,
) -> list[dict[str, Any]]:
    """Settings whose saved value differs from the one a service runs on.

    A service that has never recorded a start (it is not installed) is not
    waited for. With several replicas the most recent start counts.
    """
    definitions = [d for d in surfaced_for_level("system") if d.restart_required]
    loads = (await system_session.execute(
        select(SystemSettingsLoad.service, SystemSettingsLoad.values_json)
    )).all()
    saved = await read_system_values(system_session, definitions)
    pending: dict[str, list[str]] = {}
    for d in definitions:
        default = _default_for_key(d.key)
        value = saved.get(d.key, default)
        waiting = sorted(
            service for service, loaded in loads
            if service in restart_services(d.key) and loaded.get(d.key, default) != value
        )
        if waiting:
            pending[d.key] = waiting
    if not pending:
        return []
    writes = {
        key: (updated_at, updated_by) for key, updated_at, updated_by in await system_session.execute(
            select(SystemSetting.key, SystemSetting.updated_at, SystemSetting.updated_by)
            .where(SystemSetting.key.in_(list(pending)))
        )
    }
    items = []
    for key, services in pending.items():
        written_at, written_by = writes.get(key, (None, None))
        items.append({
            "setting_key": key,
            "written_at": written_at.isoformat() if written_at else None,
            "written_by": written_by,
            "services": services,
        })
    return sorted(items, key=lambda item: item["written_at"] or "", reverse=True)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _find_def_for_key(key: str) -> SettingDef:
    """Find the definition for ``key`` at any level for type/validation use.

    Walks model -> project -> tenant -> system so the most-specific
    definition wins (its validator is what should run on writes at that
    level). Defaults are looked up separately via ``_default_for_key``
    because override-level definitions intentionally default to None.
    """
    for level in ("model", "project", "tenant", "system"):
        if (level, key) in REGISTRY:
            return REGISTRY[(level, key)]
    raise KeyError(f"unknown setting key: {key!r}")
