"""Bug-9947: Cloud Run's verify mode for the model-service startup gate.

A minScale-0 Cloud Run service starts a container on every scale-from-zero
request, so the full gate (an Alembic subprocess for system, runtime and every
tenant) must not run when the deploy step has already migrated. Verify mode
reads the system stamp in-process and skips the gate only at ``system@head``;
every other outcome runs the full gate. The default mode is unchanged.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from src import startup_migrations
from shared.db.tenant_readiness import migration_scripts
from .result_fakes import FakeResult


SYSTEM_HEAD = migration_scripts().get_revision("system@head").revision


class _StampSession:
    def __init__(self, rows=None, error: Exception | None = None):
        self._rows = rows or []
        self._error = error
        self.statements: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, statement):
        self.statements.append(str(statement))
        if self._error is not None:
            raise self._error
        return FakeResult(self._rows)


@pytest.fixture
def full_gate(monkeypatch):
    gate = AsyncMock()
    monkeypatch.setattr(startup_migrations, "migrate_before_serve", gate)
    return gate


def _session(monkeypatch, **kwargs) -> _StampSession:
    session = _StampSession(**kwargs)
    monkeypatch.setattr(startup_migrations, "SystemSessionLocal", lambda: session)
    return session


@pytest.mark.asyncio
async def test_verify_mode_skips_the_gate_when_system_is_at_head(monkeypatch, full_gate):
    monkeypatch.setenv("MODEL_SERVICE_STARTUP_MIGRATIONS", "verify")
    session = _session(monkeypatch, rows=[SYSTEM_HEAD])

    await startup_migrations.startup_gate()

    full_gate.assert_not_awaited()
    assert session.statements == ["SELECT version_num FROM tess_system.alembic_version"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_kwargs",
    [
        {"rows": ["0001_older_revision"]},
        {"rows": []},
        {"rows": [SYSTEM_HEAD, SYSTEM_HEAD]},
        {"error": RuntimeError("relation tess_system.alembic_version does not exist")},
    ],
    ids=["behind", "missing-stamp", "ambiguous-stamp", "unreadable"],
)
async def test_verify_mode_runs_the_full_gate_unless_verified(
    monkeypatch, full_gate, session_kwargs
):
    """A new image's first start (system behind) still migrates, and nothing
    unverifiable is served without the gate."""
    monkeypatch.setenv("MODEL_SERVICE_STARTUP_MIGRATIONS", "verify")
    _session(monkeypatch, **session_kwargs)

    await startup_migrations.startup_gate()

    full_gate.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, "", "upgrade", "UPGRADE", "verfy"])
async def test_default_and_unknown_modes_always_run_the_full_gate(
    monkeypatch, full_gate, mode
):
    """Compose/Core and Helm set nothing: the full gate runs even when the
    system stamp is at head, and a misspelt mode never weakens the gate."""
    if mode is None:
        monkeypatch.delenv("MODEL_SERVICE_STARTUP_MIGRATIONS", raising=False)
    else:
        monkeypatch.setenv("MODEL_SERVICE_STARTUP_MIGRATIONS", mode)
    session = _session(monkeypatch, rows=[SYSTEM_HEAD])

    await startup_migrations.startup_gate()

    full_gate.assert_awaited_once()
    assert session.statements == []


def test_entrypoint_main_runs_the_mode_aware_gate(monkeypatch):
    gate = AsyncMock()
    monkeypatch.setattr(startup_migrations, "startup_gate", gate)

    startup_migrations.main()

    gate.assert_awaited_once()
