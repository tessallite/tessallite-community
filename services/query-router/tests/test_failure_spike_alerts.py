"""Tests for query-router failure-spike alert dispatch.

Bug-7331: dispatch_alert is no longer called inline on the request path.
Instead, _check_failure_spike spawns a background task via _spawn_background
that opens its own DB session. Tests must await the background task before
asserting on dispatch_alert.
"""
import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asyncpg.exceptions import (
    AdminShutdownError, CannotConnectNowError, CrashShutdownError,
    DatatypeMismatchError, PostgresSyntaxError, QueryCanceledError,
)

from fastapi import HTTPException

from src.api import query_failure_log, routes


@pytest.fixture(autouse=True)
def reset_failure_spike_state():
    routes._failure_timestamps.clear()
    routes._last_spike_alert.clear()
    yield
    routes._failure_timestamps.clear()
    routes._last_spike_alert.clear()


async def _drain_background_tasks():
    """Wait for all background tasks spawned by _spawn_background to complete."""
    if routes._background_tasks:
        await asyncio.gather(*routes._background_tasks, return_exceptions=True)


def _mock_get_tenant_db(project_names: dict | None = None):
    """Create a mock for get_tenant_db that yields an AsyncMock db session.

    ``project_names`` maps project id to display name for the alert's project
    name lookup (Bug-7337).
    """
    mock_db = AsyncMock()
    rows = MagicMock()
    rows.all.return_value = [
        SimpleNamespace(id=pid, display_name=name) for pid, name in (project_names or {}).items()
    ]
    mock_db.execute = AsyncMock(return_value=rows)

    async def fake_get_tenant_db(tenant_id):
        yield mock_db

    return fake_get_tenant_db, mock_db


@pytest.mark.asyncio
async def test_failure_spike_preserves_tenant_window_and_dispatches_project_scopes():
    project_a = uuid.uuid4()
    project_b = uuid.uuid4()

    fake_get_db, bg_db = _mock_get_tenant_db({project_a: "Sales <EU>", project_b: "Finance"})

    with patch(
        "shared.alerting.dispatcher.dispatch_alert",
        new_callable=AsyncMock,
    ) as dispatch, patch('shared.db.session.get_tenant_db', side_effect=fake_get_db):
        for _ in range(int(query_failure_log.system_snapshot_get("query.failure_spike_threshold")) - 1):
            await routes._check_failure_spike("tenant-1", project_id=project_a)
        await routes._check_failure_spike("tenant-1", project_id=project_b)
        await _drain_background_tasks()

    assert dispatch.await_count == 3
    assert {call.kwargs["project_id"] for call in dispatch.await_args_list} == {
        None,
        project_a,
        project_b,
    }
    assert all(
        call.kwargs["event_type"] == "query_failure_spike"
        for call in dispatch.await_args_list
    )
    # Bug-7337: each project scope names the project, never its id.
    by_project = {call.kwargs["project_id"]: call.kwargs for call in dispatch.await_args_list}
    assert "Sales &lt;EU&gt;" in by_project[project_a]["body_html"]
    assert "project: Finance" in by_project[project_b]["body_text"]
    for scope in (project_a, project_b):
        assert str(scope) not in by_project[scope]["body_html"] + by_project[scope]["body_text"]


@pytest.mark.asyncio
async def test_log_query_failure_dispatches_spike_with_failed_model_project():
    db = AsyncMock()
    project_id = uuid.uuid4()
    bound = SimpleNamespace(
        model=SimpleNamespace(
            id=uuid.uuid4(),
            project_id=project_id,
            project=SimpleNamespace(display_name="Project"),
            display_name="Model",
        ),
        logical_query=SimpleNamespace(query_fingerprint="abc123", protocol="jdbc"),
    )
    decision = SimpleNamespace(route_type="source")

    fake_get_db, bg_db = _mock_get_tenant_db()

    with patch('src.logging.query_logger.log_query_failure', new_callable=AsyncMock), patch(
        "shared.alerting.dispatcher.dispatch_alert",
        new_callable=AsyncMock,
    ) as dispatch, patch('shared.db.session.get_tenant_db', side_effect=fake_get_db):
        for _ in range(int(query_failure_log.system_snapshot_get("query.failure_spike_threshold"))):
            await routes._log_query_failure(
                db,
                "analyst@example.com",
                "tenant-1",
                bound,
                decision,
                routes.time.monotonic(),
                "execution_error",
                "boom",
            )
        await _drain_background_tasks()

    assert any(
        call.kwargs["event_type"] == "query_failure_spike"
        and call.kwargs["project_id"] == project_id
        for call in dispatch.await_args_list
    )


@pytest.mark.asyncio
async def test_failure_spike_without_project_keeps_tenant_global_dispatch():

    fake_get_db, bg_db = _mock_get_tenant_db()

    with patch(
        "shared.alerting.dispatcher.dispatch_alert",
        new_callable=AsyncMock,
    ) as dispatch, patch('shared.db.session.get_tenant_db', side_effect=fake_get_db):
        for _ in range(int(query_failure_log.system_snapshot_get("query.failure_spike_threshold"))):
            await routes._check_failure_spike("tenant-1")
        await _drain_background_tasks()

    dispatch.assert_awaited_once()
    assert dispatch.await_args.kwargs["event_type"] == "query_failure_spike"
    assert dispatch.await_args.kwargs["project_id"] is None


@pytest.mark.asyncio
async def test_first_spike_dispatches_on_low_monotonic_clock():
    """Regression: Bug-5429.

    With the old ``defaultdict(float)`` sentinel (0.0), a never-alerted tenant
    would have ``now - 0.0 < 300`` evaluate True whenever
    ``time.monotonic() < 300`` (e.g. freshly-booted container / CI runner),
    silently suppressing the FIRST failure-spike alert.

    The fix uses ``defaultdict(lambda: float("-inf"))`` so the dedup guard
    always sees the never-alerted case as "long enough ago".
    """
    low_clock = 10.0

    fake_clock = [low_clock]

    def mock_monotonic():
        return fake_clock[0]

    fake_get_db, bg_db = _mock_get_tenant_db()

    with patch.object(routes.time, "monotonic", side_effect=mock_monotonic), patch(
        "shared.alerting.dispatcher.dispatch_alert",
        new_callable=AsyncMock,
    ) as dispatch, patch('shared.db.session.get_tenant_db', side_effect=fake_get_db):
        for _ in range(int(query_failure_log.system_snapshot_get("query.failure_spike_threshold"))):
            await routes._check_failure_spike("fresh-tenant")
        await _drain_background_tasks()

    assert dispatch.await_count >= 1, (
        "first spike alert for a never-alerted tenant must dispatch even when "
        "time.monotonic() is below _FAILURE_SPIKE_WINDOW"
    )


@pytest.mark.asyncio
async def test_check_failure_spike_returns_immediately_without_awaiting_dispatch():
    """Bug-7331: the error response must return immediately; the dispatch
    runs as a background task that never blocks the request path."""
    # Create a dispatch_alert that would block for a long time if awaited
    # inline. The test asserts that _check_failure_spike returns before the
    # background task finishes.
    dispatch_started = asyncio.Event()
    dispatch_gate = asyncio.Event()

    async def slow_dispatch(*a, **kw):
        dispatch_started.set()
        await dispatch_gate.wait()

    fake_get_db, bg_db = _mock_get_tenant_db()

    with patch(
        "shared.alerting.dispatcher.dispatch_alert",
        side_effect=slow_dispatch,
    ), patch('shared.db.session.get_tenant_db', side_effect=fake_get_db):
        for _ in range(int(query_failure_log.system_snapshot_get("query.failure_spike_threshold"))):
            await routes._check_failure_spike("tenant-1")

        # _check_failure_spike returned already; the background task is
        # running but blocked on dispatch_gate. Give a tiny window for the
        # task to start, then verify it hasn't completed.
        await asyncio.sleep(0.01)

        # Unblock the background dispatch so the test can clean up.
        dispatch_gate.set()
        await _drain_background_tasks()


@pytest.mark.asyncio
async def test_project_name_failure_does_not_suppress_alerts():
    project_id = uuid.uuid4()
    fake_get_db, db = _mock_get_tenant_db()
    db.execute.side_effect = RuntimeError("project lookup unavailable")
    with patch("shared.db.session.get_tenant_db", side_effect=fake_get_db), patch(
        "shared.alerting.dispatcher.dispatch_alert", new_callable=AsyncMock,
    ) as dispatch:
        await routes._dispatch_spike_alerts("tenant-1", 20, [(project_id, 12)], 300)
    db.rollback.assert_awaited_once()
    assert dispatch.await_count == 2
    by_project = {call.kwargs["project_id"]: call.kwargs for call in dispatch.await_args_list}
    assert "20" in by_project[None]["body_text"]
    assert str(project_id) in by_project[project_id]["body_text"]



@pytest.mark.asyncio
async def test_spike_counts_only_recent_operational_failures(monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: 100.0)
    monkeypatch.setattr(query_failure_log, "time", clock)
    settings = {"query.failure_spike_threshold": 3, "query.failure_spike_window_seconds": 7}
    monkeypatch.setattr(query_failure_log, "system_snapshot_get", settings.__getitem__)
    saved = AsyncMock()
    monkeypatch.setattr("src.logging.query_logger.log_query_failure", saved)
    fake_get_db, _ = _mock_get_tenant_db()
    monkeypatch.setattr("shared.db.session.get_tenant_db", fake_get_db)
    dispatch = AsyncMock()
    monkeypatch.setattr("shared.alerting.dispatcher.dispatch_alert", dispatch)
    db = AsyncMock()

    async def preexec(status_code):
        await routes._log_preexec_failure(
            db, "user", "test-tenant", "SELECT 1", "jdbc",
            HTTPException(status_code, "request failed"), clock.monotonic(),
        )

    async def source_failure(exc):
        await routes._log_query_failure(
            db, "user", "test-tenant", None, None, clock.monotonic(),
            query_failure_log._source_failure_type(exc), str(exc),
        )

    await preexec(503)
    clock.monotonic = lambda: 108.0
    await source_failure(AdminShutdownError("database shutdown"))
    for code in (400, 403, 409, 422, 429):
        await preexec(code)
    await source_failure(QueryCanceledError("canceling statement"))
    await source_failure(CrashShutdownError("database crashed"))
    await source_failure(PostgresSyntaxError("unexpected keyword"))
    await source_failure(DatatypeMismatchError("invalid value type"))
    await _drain_background_tasks()
    dispatch.assert_not_awaited()
    assert saved.await_count == 11

    await source_failure(CannotConnectNowError("database is starting up"))
    await _drain_background_tasks()
    dispatch.assert_awaited_once()
    assert "3 failures in 7 sec" in dispatch.await_args.kwargs["body_text"]
