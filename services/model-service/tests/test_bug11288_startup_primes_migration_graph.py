"""Bug-11288: the migration graph is loaded at startup, not in the first sign-in.

Every tenant session runs a readiness check that needs the tenant head from the
Alembic graph. Loaded lazily, the first session after a restart parsed every
migration file inside the user's request: the first XMLA sign-in paid it.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from alembic.script import ScriptDirectory

import shared.db.tenant_readiness as readiness


@pytest.mark.asyncio
async def test_bug11288_startup_loads_graph_and_first_check_loads_nothing(monkeypatch):
    import src.main as app_main
    from src import licensing_guard as guard

    async def _noop(*_a, **_k):
        return None

    monkeypatch.setattr(app_main, "refresh_system_snapshot", _noop)
    monkeypatch.setattr(guard, "reload_license_manager", AsyncMock())

    loads: list[str] = []
    real_from_config = ScriptDirectory.from_config.__func__

    def _counting_from_config(cls, config):
        loads.append(config.config_file_name)
        return real_from_config(cls, config)

    monkeypatch.setattr(ScriptDirectory, "from_config", classmethod(_counting_from_config))
    monkeypatch.setattr(readiness, "_tenant_head", None, raising=False)
    readiness.migration_scripts.cache_clear()

    class _Scalars:
        def __init__(self, values):
            self._values = values

        def all(self):
            return list(self._values)

    class _Result:
        def __init__(self, values):
            self._values = values

        def scalars(self):
            return _Scalars(self._values)

    class _Connection:
        def begin(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def execute(self, statement, _params=None):
            if "version_num" in str(statement):
                return _Result([readiness.required_tenant_revision()])
            return _Result([])

    class _Engine:
        def connect(self):
            return _Connection()

    async with app_main.lifespan(app_main.app):
        loaded_at_startup = len(loads)
        await readiness.ensure_tenant_schema_ready(
            _Engine(),
            tenant_slug="acme-demo",
            quoted_schema='"acme-demo_meta"',
            operation="tenant database session acquisition",
        )

    assert loaded_at_startup == 1
    assert len(loads) == 1
