"""Bug-9054: the shared metadata readiness probe is bounded and read-only."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import shared.service_readiness as readiness


class _Session:
    def __init__(self):
        self.invalidated = False
        self.exited = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        self.exited = True
        return False

    async def execute(self, _statement):
        return None

    async def invalidate(self):
        self.invalidated = True


@pytest.mark.asyncio
@pytest.mark.parametrize("during_connect", [True, False])
async def test_metadata_probe_hides_dependency_errors(monkeypatch, during_connect):
    def unavailable(*_):
        raise RuntimeError("private database details")

    session = _Session()
    session.execute = unavailable
    monkeypatch.setattr(
        "shared.db.session.SystemSessionLocal", unavailable if during_connect else lambda: session
    )
    assert await readiness.probe_metadata_database() == (False, "metadata database unavailable")
    assert session.invalidated is not during_connect


class _HangingSession(_Session):
    async def execute(self, _statement):
        await asyncio.sleep(1)


@pytest.mark.asyncio
async def test_probe_metadata_database_returns_ok_for_a_successful_select(monkeypatch):
    monkeypatch.setattr("shared.db.session.SystemSessionLocal", lambda: _Session())
    monkeypatch.setattr(
        readiness,
        "get_settings",
        lambda: SimpleNamespace(READINESS_PROBE_TIMEOUT_SECONDS=0.2),
    )

    assert await readiness.probe_metadata_database() == (True, "ok")


@pytest.mark.asyncio
async def test_probe_metadata_database_fails_closed_on_timeout(monkeypatch):
    hanging_session = _HangingSession()
    monkeypatch.setattr("shared.db.session.SystemSessionLocal", lambda: hanging_session)
    monkeypatch.setattr(
        readiness,
        "get_settings",
        lambda: SimpleNamespace(READINESS_PROBE_TIMEOUT_SECONDS=0.001),
    )

    ready, detail = await readiness.probe_metadata_database()

    assert ready is False
    assert detail == "metadata database probe timed out"
    assert hanging_session.invalidated is True
    assert hanging_session.exited is True


@pytest.mark.asyncio
async def test_probe_recovers_after_a_timed_out_connection_is_discarded(monkeypatch):
    sessions = iter((_HangingSession(), _Session()))
    monkeypatch.setattr("shared.db.session.SystemSessionLocal", lambda: next(sessions))
    monkeypatch.setattr(
        readiness,
        "get_settings",
        lambda: SimpleNamespace(READINESS_PROBE_TIMEOUT_SECONDS=0.001),
    )

    assert await readiness.probe_metadata_database() == (
        False,
        "metadata database probe timed out",
    )
    assert await readiness.probe_metadata_database() == (True, "ok")


class _RuntimeLedgerSession(_Session):
    """Runtime session whose ``receipts.alembic_version`` holds ``rows``."""

    def __init__(self, rows):
        super().__init__()
        self.rows = list(rows)
        self.statements: list[str] = []

    async def execute(self, statement):
        self.statements.append(str(statement))
        rows = self.rows
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))


def _runtime_head() -> str:
    from shared.db.tenant_readiness import migration_scripts

    return str(migration_scripts().get_revision("runtime@head").revision)


def _use_runtime_session(monkeypatch, session):
    async def _get_factory():
        return lambda: session

    monkeypatch.setattr(
        "shared.db.runtime.get_runtime_session_factory", _get_factory
    )
    monkeypatch.setattr(
        readiness,
        "get_settings",
        lambda: SimpleNamespace(READINESS_PROBE_TIMEOUT_SECONDS=0.2),
    )


@pytest.mark.asyncio
async def test_probe_runtime_database_returns_ok_at_the_runtime_head(monkeypatch):
    session = _RuntimeLedgerSession([_runtime_head()])
    _use_runtime_session(monkeypatch, session)

    assert await readiness.probe_runtime_database() == (True, "ok")
    assert session.statements == ["SELECT version_num FROM receipts.alembic_version"]


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [["0235_runtime_workarea_last_used"], [], ["9999_newer"]])
async def test_probe_runtime_database_fails_closed_off_the_runtime_head(monkeypatch, rows):
    """Bug-10511: a reachable runtime DB on an older (or newer, or unmigrated)
    schema must not report ready."""
    _use_runtime_session(monkeypatch, _RuntimeLedgerSession(rows))

    ready, detail = await readiness.probe_runtime_database()
    assert ready is False
    assert detail == "runtime schema mismatch"


@pytest.mark.asyncio
async def test_probe_runtime_database_fails_closed_on_error(monkeypatch):
    async def _boom():
        raise RuntimeError("not configured")

    monkeypatch.setattr("shared.db.runtime.get_runtime_session_factory", _boom)
    monkeypatch.setattr(
        readiness,
        "get_settings",
        lambda: SimpleNamespace(READINESS_PROBE_TIMEOUT_SECONDS=0.2),
    )

    ready, detail = await readiness.probe_runtime_database()
    assert ready is False
    assert detail == "runtime database unavailable"
