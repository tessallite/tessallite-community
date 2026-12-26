"""Bug-9192/Bug-9608 — retained engines have bounded pools.

RFGPT-002: the per-engine pool_size bound is necessary but not sufficient —
the process must also bound how many tenant engines it retains.
"""
from __future__ import annotations

import ast
import inspect
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

import shared.db.session as db_session
from shared.config.settings import Settings


def test_bug9192_all_session_engines_are_bounded_or_null_pool() -> None:
    tree = ast.parse(inspect.getsource(db_session))
    factory_names = {"create_async_engine"}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "sqlalchemy.ext.asyncio":
            factory_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "create_async_engine"
            )
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id in factory_names)
            or (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "create_async_engine"
            )
        )
    ]
    assert len(calls) == 5

    pooled_calls = 0
    for call in calls:
        keywords = {kw.arg: kw.value for kw in call.keywords if kw.arg}
        poolclass = keywords.get("poolclass")
        if isinstance(poolclass, ast.Name) and poolclass.id == "NullPool":
            continue

        pooled_calls += 1
        # Owner decision 2026-09-30: pool arguments come only from the shared
        # rules (shared/db/pooling.py): an explicit cap, or unlimited
        # concurrency with a small retained set whose extras close on return.
        assert "pool_size" not in keywords and "max_overflow" not in keywords
        spread = [kw.value for kw in call.keywords if kw.arg is None]
        assert len(spread) == 1 and isinstance(spread[0], ast.Call)
        assert getattr(spread[0].func, "id", None) == "internal_pool_kwargs"
        size_arg = spread[0].args[0]
        assert isinstance(size_arg, ast.Attribute) and size_arg.value.id == "settings"
        assert size_arg.attr in {"SYSTEM_DB_POOL_SIZE", "TENANT_DB_POOL_SIZE"}

    assert pooled_calls == 3
    from shared.db.pooling import internal_pool_kwargs

    expected = internal_pool_kwargs(db_session.settings.SYSTEM_DB_POOL_SIZE, db_session.settings)
    assert db_session._system_engine.pool.size() == expected["pool_size"]


def test_bug10098_tenant_pool_accepts_unlimited_and_any_explicit_cap() -> None:
    """Bug-10098 (owner decision 2026-09-17): the tenant pool follows the
    system pool's contract — 0 is unlimited, any positive value is an
    explicit cap, and the old 32-connection retained product no longer
    rejects a configuration."""
    assert Settings(TENANT_DB_POOL_SIZE=0).TENANT_DB_POOL_SIZE == 0
    assert Settings(TENANT_DB_POOL_SIZE=16, TENANT_ENGINE_CACHE_MAX=16).TENANT_DB_POOL_SIZE == 16
    with pytest.raises(ValidationError):
        Settings(TENANT_DB_POOL_SIZE=-1)


def test_bug9646_optimizer_values_reuse_the_shared_d20_resource_contract() -> None:
    selected = Settings(
        TENANT_DB_POOL_SIZE=4,
        TENANT_ENGINE_CACHE_MAX=8,
    )
    assert selected.TENANT_DB_POOL_SIZE == 4
    assert selected.TENANT_ENGINE_CACHE_MAX == 8
    assert selected.TENANT_DB_POOL_SIZE * selected.TENANT_ENGINE_CACHE_MAX == 32


@pytest.mark.asyncio
async def test_bug9192_tenant_engine_cache_is_lru_bounded_and_disposes(monkeypatch):
    """More tenant identities than the cache limit must dispose LRU engines."""
    db_session._tenant_engines.clear()
    db_session._tenant_snapshot_engines.clear()
    monkeypatch.setattr(db_session, "_tenant_engine_cache_max", lambda: 2)

    disposed: list[object] = []

    class _FakeEngine:
        async def dispose(self) -> None:
            disposed.append(self)

    async def _resolve(tenant_id: str):
        return "postgresql+asyncpg://u:p@localhost/db", f'"{tenant_id}_meta"'

    def _create_engine(*_a, **_k):
        assert _k["pool_size"] == db_session.settings.TENANT_DB_POOL_SIZE
        assert _k["max_overflow"] == 0
        return _FakeEngine()

    monkeypatch.setattr(db_session, "_resolve_tenant_dsn", _resolve)
    monkeypatch.setattr(db_session, "create_async_engine", _create_engine)
    monkeypatch.setattr(
        db_session, "ensure_tenant_schema_ready", AsyncMock()
    )
    monkeypatch.setattr(
        db_session, "async_sessionmaker", lambda *_a, **_k: object()
    )

    await db_session.get_tenant_session_factory("t1")
    await db_session.get_tenant_session_factory("t2")
    assert set(db_session._tenant_engines) == {"t1", "t2"}

    # Touch t1 so t2 becomes the LRU victim when t3 arrives.
    await db_session.get_tenant_session_factory("t1")
    await db_session.get_tenant_session_factory("t3")

    assert set(db_session._tenant_engines) == {"t1", "t3"}
    assert "t2" not in db_session._tenant_engines
    assert len(disposed) == 1

    # Re-creating t2 should dispose another LRU entry (t1) and keep the bound.
    await db_session.get_tenant_session_factory("t2")
    assert len(db_session._tenant_engines) == 2
    assert "t2" in db_session._tenant_engines
    assert len(disposed) == 2

    db_session._tenant_engines.clear()
    db_session._tenant_snapshot_engines.clear()


@pytest.mark.parametrize("size", [0, 1, 4, 64])
def test_system_pool_accepts_unlimited_or_explicit_positive_size(size):
    assert Settings(SYSTEM_DB_POOL_SIZE=size).SYSTEM_DB_POOL_SIZE == size


def test_system_pool_rejects_negative_size():
    with pytest.raises(ValidationError):
        Settings(SYSTEM_DB_POOL_SIZE=-1)


@pytest.mark.parametrize("setting", ["SYSTEM_DB_POOL_SIZE", "TENANT_DB_POOL_SIZE"])
@pytest.mark.parametrize("size,count", [(0, 40), (4, 4)])
def test_pool_checkout_respects_configured_limit(setting, size, count):
    """Exercise SQLAlchemy pool semantics with real connections held together,
    for the system pool and (Bug-10098) the tenant pool alike."""
    import sqlite3
    from sqlalchemy.pool import QueuePool
    from sqlalchemy.exc import TimeoutError

    pool = QueuePool(
        lambda: sqlite3.connect(":memory:"),
        pool_size=getattr(Settings(**{setting: size}), setting),
        max_overflow=0, timeout=0.01,
    )
    connections = []
    try:
        for _ in range(count):
            connections.append(pool.connect())
        assert len(connections) == count
        if size:
            with pytest.raises(TimeoutError):
                pool.connect()
    finally:
        for connection in connections:
            connection.close()
        pool.dispose()


# --- TENANT_DB_POOL_TOTAL: one bound for all tenant pools of a process -------


def _pool_settings(**values):
    defaults = {
        "TENANT_DB_POOL_SIZE": 4,
        "TENANT_ENGINE_CACHE_MAX": 8,
        "TENANT_DB_POOL_TOTAL": 0,
        "DB_POOL_RETAINED": 2,
    }
    return type("S", (), {**defaults, **values})()


def test_tenant_pool_total_is_off_by_default_and_rejects_negatives():
    assert Settings().TENANT_DB_POOL_TOTAL == 0
    assert Settings(TENANT_DB_POOL_TOTAL=12).TENANT_DB_POOL_TOTAL == 12
    with pytest.raises(ValidationError):
        Settings(TENANT_DB_POOL_TOTAL=-1)


@pytest.mark.parametrize(
    "size,cache_max,total,kept,overflow,engines",
    [
        (4, 8, 0, 4, 0, 8),      # off: the two existing settings alone decide
        (4, 8, 12, 4, 0, 3),     # 3 engines x 4 = 12
        (4, 8, 14, 4, 0, 3),     # never rounds up past the total
        (4, 8, 100, 4, 0, 8),    # the cache maximum still applies
        (4, 8, 2, 2, 0, 1),      # per-tenant size clamped to the total
        (0, 8, 0, 2, -1, 8),     # unlimited, off
        (0, 8, 6, 2, -1, 3),     # unlimited: bounds the retained set only
        (0, 8, 1, 1, -1, 1),     # unlimited, retained clamped
    ],
)
def test_tenant_pool_total_bounds_cached_engines_times_kept_size(
    size, cache_max, total, kept, overflow, engines,
):
    from shared.db.pooling import internal_pool_kwargs, tenant_engine_cache_limit

    settings = _pool_settings(
        TENANT_DB_POOL_SIZE=size, TENANT_ENGINE_CACHE_MAX=cache_max,
        TENANT_DB_POOL_TOTAL=total,
    )
    kwargs = internal_pool_kwargs(size, settings, total=total)

    assert kwargs["pool_size"] == kept
    assert kwargs["max_overflow"] == overflow
    assert kwargs["pool_use_lifo"] is True
    assert tenant_engine_cache_limit(settings) == engines
    if total:
        assert kwargs["pool_size"] * tenant_engine_cache_limit(settings) <= total


@pytest.mark.asyncio
async def test_tenant_pool_total_evicts_and_disposes_through_the_engine_cache(monkeypatch):
    """Pools of 4 under a total of 8: two tenants are cached; a third disposes
    the least recently used engine."""
    db_session._tenant_engines.clear()
    db_session._tenant_snapshot_engines.clear()
    monkeypatch.setattr(db_session.settings, "TENANT_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db_session.settings, "TENANT_ENGINE_CACHE_MAX", 8)
    monkeypatch.setattr(db_session.settings, "TENANT_DB_POOL_TOTAL", 8)

    disposed: list[str] = []
    pool_sizes: list[int] = []

    class _FakeEngine:
        def __init__(self, name: str) -> None:
            self.name = name

        async def dispose(self) -> None:
            disposed.append(self.name)

    created: list[_FakeEngine] = []

    async def _resolve(tenant_id: str):
        return "postgresql+asyncpg://u:p@localhost/db", f'"{tenant_id}_meta"'

    def _create_engine(*_a, **kwargs):
        pool_sizes.append(kwargs["pool_size"])
        assert kwargs["max_overflow"] == 0
        engine = _FakeEngine(kwargs["connect_args"]["server_settings"]["search_path"])
        created.append(engine)
        return engine

    monkeypatch.setattr(db_session, "_resolve_tenant_dsn", _resolve)
    monkeypatch.setattr(db_session, "create_async_engine", _create_engine)
    monkeypatch.setattr(db_session, "ensure_tenant_schema_ready", AsyncMock())
    monkeypatch.setattr(db_session, "async_sessionmaker", lambda *_a, **_k: object())
    try:
        for tenant in ("t1", "t2", "t3"):
            await db_session.get_tenant_session_factory(tenant)
            assert len(db_session._tenant_engines) * 4 <= 8

        assert list(db_session._tenant_engines) == ["t2", "t3"]
        assert disposed == ['"t1_meta",public']
        assert pool_sizes == [4, 4, 4]
    finally:
        db_session._tenant_engines.clear()
        db_session._tenant_snapshot_engines.clear()


class _FakePool:
    def __init__(self, checked_out: int) -> None:
        self._checked_out = checked_out

    def checkedout(self) -> int:
        return self._checked_out


class _FakePooledEngine:
    def __init__(self, checked_out: int) -> None:
        self.sync_engine = type("E", (), {"pool": _FakePool(checked_out)})()
        self.disposed = 0

    async def dispose(self) -> None:
        self.disposed += 1


@pytest.mark.asyncio
async def test_release_idle_tenant_connections_closes_only_an_unused_pool():
    db_session._tenant_engines.clear()
    idle, busy = _FakePooledEngine(0), _FakePooledEngine(1)
    db_session._tenant_engines["idle"] = (idle, object())
    db_session._tenant_engines["busy"] = (busy, object())
    try:
        assert await db_session.release_idle_tenant_connections("idle") is True
        assert await db_session.release_idle_tenant_connections("busy") is False
        assert await db_session.release_idle_tenant_connections("unknown") is False

        assert idle.disposed == 1
        # Other work has a connection checked out: its pool is left alone.
        assert busy.disposed == 0
        # The engines stay cached, in their order: releasing is not use and
        # does not evict.
        assert list(db_session._tenant_engines) == ["idle", "busy"]
        assert db_session._tenant_engines["idle"][0] is idle
    finally:
        db_session._tenant_engines.clear()
