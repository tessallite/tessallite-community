"""Bug-10490: the runtime pool keeps room for receipts and readiness beside builds."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from shared.config.settings import Settings
from shared.db import runtime


def test_default_pool_covers_default_build_admission_plus_two() -> None:
    fields = Settings.model_fields
    builds = fields["RUNTIME_WORKAREA_MAX_CONCURRENT_BUILDS"].default
    assert fields["RUNTIME_DB_POOL_SIZE"].default >= builds + 2


@pytest.mark.parametrize(
    ("configured", "builds", "expected"),
    [(2, 4, 6), (10, 4, 10), (2, 12, 14)],
)
def test_pool_never_smaller_than_build_admission_plus_two(configured, builds, expected) -> None:
    settings = SimpleNamespace(
        RUNTIME_DB_POOL_SIZE=configured, RUNTIME_WORKAREA_MAX_CONCURRENT_BUILDS=builds
    )
    assert runtime.runtime_pool_size(settings) == expected


@pytest.mark.asyncio
async def test_engine_is_created_with_the_sized_pool(monkeypatch) -> None:
    captured = {}

    def fake_engine(url, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(runtime, "_runtime_engine", None)
    monkeypatch.setattr(runtime, "_runtime_factory", None)
    monkeypatch.setattr(runtime, "create_async_engine", fake_engine)
    monkeypatch.setattr(runtime, "async_sessionmaker", lambda *a, **k: object())
    monkeypatch.setattr(
        runtime,
        "get_settings",
        lambda: SimpleNamespace(
            RUNTIME_DATABASE_URL="postgresql+asyncpg://app@db/tessallite_runtime",
            RUNTIME_DB_POOL_SIZE=2,
            RUNTIME_WORKAREA_MAX_CONCURRENT_BUILDS=4,
        ),
    )
    await runtime.get_runtime_session_factory()
    assert captured["pool_size"] == 6
    assert captured["max_overflow"] == 0
