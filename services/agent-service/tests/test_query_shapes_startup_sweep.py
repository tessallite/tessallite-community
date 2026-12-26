"""Bug-10094 (QSE-17): stored query-shape documents that fail this platform
version's validation are reported when the agent service starts, not only when
a user's question is refused."""
from __future__ import annotations

import copy
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from shared.metrics import AGENT_SHAPE_REGISTRY_INVALID
from src.planning.matcher import load_default_registry_document


def _invalid_document() -> dict:
    bad = copy.deepcopy(load_default_registry_document())
    for entry in bad["families"]["category_breakdown"]:
        if entry["id"] == "single_category_breakdown":
            entry["shape"] = "distribution"
    return bad


def _factory(rows):
    class _Db:
        async def execute(self, _stmt):
            return SimpleNamespace(all=lambda: rows)

    @asynccontextmanager
    async def factory():
        yield _Db()

    return factory


def _startup_count() -> float:
    return AGENT_SHAPE_REGISTRY_INVALID.labels(source="startup")._value.get()


@pytest.mark.asyncio
async def test_sweep_reports_each_invalid_project_across_tenants(caplog):
    from src.planning import registry_sweep

    factories = {
        "acme": _factory([
            ("proj-good", load_default_registry_document()),
            ("proj-bad", _invalid_document()),
        ]),
        "globex": _factory([("proj-bad-2", _invalid_document())]),
    }

    async def tenant_factory(slug):
        if slug == "down":
            raise ConnectionError("tenant database unreachable")
        return factories[slug]

    before = _startup_count()
    with (
        patch.object(registry_sweep, "active_tenant_slugs",
                     AsyncMock(return_value=["acme", "down", "globex"])),
        patch.object(registry_sweep, "get_tenant_session_factory", tenant_factory),
        caplog.at_level(logging.ERROR, logger=registry_sweep.__name__),
    ):
        result = await registry_sweep.sweep_stored_shape_registries()

    assert result == {"invalid_projects": 2, "tenants_failed": 1}
    assert _startup_count() - before == 2
    reported = " ".join(r.getMessage() for r in caplog.records)
    assert "acme project proj-bad:" in reported
    assert "globex project proj-bad-2:" in reported
    assert "proj-good" not in reported
    assert "shape is fixed by the platform" in reported


@pytest.mark.asyncio
async def test_service_startup_runs_the_sweep_and_still_starts_when_it_fails():
    import src.main as main

    sweep = AsyncMock(side_effect=RuntimeError("system database down"))
    with (
        patch.object(main, "refresh_system_snapshot", AsyncMock()),
        patch("shared.core_restart.recover_owner", AsyncMock()),
        patch.object(main, "_init_webhook_client", AsyncMock()),
        patch.object(main, "_close_webhook_client", AsyncMock()),
        patch("src.planning.registry_sweep.sweep_stored_shape_registries", sweep),
    ):
        async with main.lifespan(main.app):
            pass

    sweep.assert_awaited_once()
