"""Core restart alert uses the durable incident and the existing dispatcher."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import core_restart
from tests.conftest import async_gen_from, make_mock_db


class _SettingSession:
    """One locked system-settings row, as the incident record is stored."""

    def __init__(self, setting):
        self.setting = setting

    def __call__(self):
        return self

    async def __aenter__(self): return self
    async def __aexit__(self, *_args): return None
    def begin(self): return self

    async def get(self, *_args, **kwargs):
        assert kwargs["with_for_update"] is True
        return self.setting


@pytest.mark.asyncio
async def test_durable_tenant_claim_is_idempotent_and_done_only_when_delivered(monkeypatch):
    setting = SimpleNamespace(value_json={"id": "incident-1", "cleaned": {}, "alert_pending": True})
    monkeypatch.setattr(core_restart, "SystemSessionLocal", _SettingSession(setting))
    assert await core_restart._claim_alert("incident-1", "tenant-a") is True
    assert await core_restart._claim_alert("incident-1", "tenant-a") is False  # claim held
    assert await core_restart._claim_alert("incident-1", "tenant-b") is True
    assert await core_restart._claim_alert("older-incident", "tenant-c") is False
    await core_restart._finish_tenant_alert("incident-1", "tenant-a", delivered=True)
    await core_restart._finish_tenant_alert("incident-1", "tenant-b", delivered=False)
    assert setting.value_json["alerted_tenants"] == ["tenant-a"]
    # Bug-10455: the failed tenant is retried; the delivered one never again.
    assert await core_restart._complete_alert("incident-1", ["tenant-a", "tenant-b"]) is True
    assert setting.value_json["alert_pending"] is True
    assert await core_restart._claim_alert("incident-1", "tenant-a") is False
    assert await core_restart._claim_alert("incident-1", "tenant-b") is True
    await core_restart._finish_tenant_alert("incident-1", "tenant-b", delivered=True)
    assert await core_restart._complete_alert("incident-1", ["tenant-a", "tenant-b"]) is False
    assert setting.value_json["alert_pending"] is False
    assert await core_restart._claim_alert("incident-1", "tenant-c") is False


@pytest.mark.asyncio
async def test_a_claim_abandoned_by_a_crash_is_taken_again_after_it_goes_stale(monkeypatch):
    from datetime import timedelta

    stale = (datetime.now(timezone.utc) - timedelta(seconds=core_restart._CLAIM_STALE_SECONDS + 1))
    setting = SimpleNamespace(value_json={
        "id": "incident-1", "alert_pending": True,
        "alert_claims": {"tenant-a": stale.isoformat()}, "alert_attempts": {"tenant-a": 1},
    })
    monkeypatch.setattr(core_restart, "SystemSessionLocal", _SettingSession(setting))
    assert await core_restart._claim_alert("incident-1", "tenant-a") is True
    assert setting.value_json["alert_attempts"]["tenant-a"] == 2


@pytest.mark.asyncio
async def test_retries_are_bounded_and_the_give_up_is_recorded(monkeypatch):
    setting = SimpleNamespace(value_json={
        "id": "incident-1", "alert_pending": True,
        "alert_attempts": {"tenant-a": core_restart.MAX_ALERT_ATTEMPTS - 1},
    })
    monkeypatch.setattr(core_restart, "SystemSessionLocal", _SettingSession(setting))
    assert await core_restart._claim_alert("incident-1", "tenant-a") is True
    assert await core_restart._finish_tenant_alert("incident-1", "tenant-a", delivered=False) is True
    assert setting.value_json["alert_given_up"] == ["tenant-a"]
    assert await core_restart._complete_alert("incident-1", ["tenant-a"]) is False


@pytest.mark.asyncio
async def test_failed_delivery_then_later_success_with_real_state(monkeypatch):
    """T20-A6-07: a failed first send leaves the alert owed; the next hook call
    delivers it; a further call after success sends nothing."""
    setting = SimpleNamespace(value_json={
        "id": "c172feda-73e6-4f72-8371-f1a38d23aa3b", "process": "scheduler", "exit_code": -9,
        "exited_at": "2026-09-28T10:00:00+00:00", "cleaned": {}, "alert_pending": True,
    })
    monkeypatch.setattr(core_restart, "SystemSessionLocal", _SettingSession(setting))
    async def last(): return dict(setting.value_json)
    async def tenants(): return ["tenant-a"]
    logs = []
    async def log(_restart_id, tenant, status, sent, _detail): logs.append((tenant, status, sent))
    db = make_mock_db()
    result = MagicMock()
    result.scalar_one_or_none.return_value = "route-id"
    db.execute = AsyncMock(return_value=result)
    monkeypatch.setattr(core_restart, "last_restart", last)
    monkeypatch.setattr(core_restart, "active_tenant_slugs", tenants)
    monkeypatch.setattr(core_restart, "_log_alert", log)
    monkeypatch.setattr(core_restart, "get_tenant_db", lambda _t: async_gen_from(db)())
    dispatch = AsyncMock(side_effect=[0, 1])
    monkeypatch.setattr(core_restart, "dispatch_alert", dispatch)

    assert await core_restart.send_core_restarted_alerts() is True
    assert await core_restart.send_core_restarted_alerts() is False
    assert await core_restart.send_core_restarted_alerts() is False
    assert dispatch.await_count == 2
    assert logs == [("tenant-a", "failed", 0), ("tenant-a", "sent", 1)]
    assert setting.value_json["alert_pending"] is False


@pytest.mark.asyncio
async def test_alert_writes_system_admin_event_without_credentials(monkeypatch):
    events = []
    class Session:
        async def __aenter__(self): return self
        async def __aexit__(self, *_args): return None
        def begin(self): return self
        def add(self, event): events.append(event)
    monkeypatch.setattr(core_restart, "SystemSessionLocal", Session)
    restart_id = "c172feda-73e6-4f72-8371-f1a38d23aa3b"
    await core_restart._log_alert(restart_id, "tenant-a", "sent", 1, {
        "process": "scheduler", "exit_code": -9,
        "exited_at": "2026-09-28T10:00:00+00:00",
        "restart_duration_seconds": 47.2, "cleaned": {"scheduler": {"jobs": 2}},
    })
    assert len(events) == 1
    assert events[0].action == "core.restarted_alert"
    assert events[0].detail["tenant"] == "tenant-a"
    assert events[0].detail["channels_sent"] == 1
    assert "webhook" not in str(events[0].detail)


@pytest.mark.asyncio
async def test_one_alert_per_restart_per_tenant_with_fields_and_no_route_notice(monkeypatch, caplog):
    restart = {
        "id": "c172feda-73e6-4f72-8371-f1a38d23aa3b",
        "process": "scheduler", "exit_code": -9,
        "exited_at": "2026-09-28T10:00:00+00:00",
        "cleaned": {"scheduler": {"job_attempts_failed": 2}},
        "alert_pending": True,
    }
    claimed: set[tuple[str, str]] = set()
    async def claim(restart_id, tenant):
        key = (restart_id, tenant)
        if key in claimed:
            return False
        claimed.add(key)
        return True
    async def tenants():
        return ["configured", "unconfigured"]
    async def last():
        return restart
    logs = []
    async def log(restart_id, tenant, status, sent, detail):
        logs.append((restart_id, tenant, status, sent, detail))
    configured_db = make_mock_db()
    configured_result = MagicMock()
    configured_result.scalar_one_or_none.return_value = "route-id"
    configured_db.execute = AsyncMock(return_value=configured_result)
    empty_db = make_mock_db()
    empty_result = MagicMock()
    empty_result.scalar_one_or_none.return_value = None
    empty_db.execute = AsyncMock(return_value=empty_result)
    def db_for(tenant):
        return async_gen_from(configured_db if tenant == "configured" else empty_db)()
    dispatch = AsyncMock(return_value=1)
    monkeypatch.setattr(core_restart, "last_restart", last)
    monkeypatch.setattr(core_restart, "active_tenant_slugs", tenants)
    monkeypatch.setattr(core_restart, "_claim_alert", claim)
    monkeypatch.setattr(core_restart, "_log_alert", log)
    monkeypatch.setattr(core_restart, "_complete_alert", AsyncMock(return_value=False))
    monkeypatch.setattr(core_restart, "_finish_tenant_alert", AsyncMock(return_value=False))
    monkeypatch.setattr(core_restart, "get_tenant_db", db_for)
    monkeypatch.setattr(core_restart, "dispatch_alert", dispatch)

    await core_restart.send_core_restarted_alerts()
    await core_restart.send_core_restarted_alerts()

    dispatch.assert_awaited_once()
    kwargs = dispatch.await_args.kwargs
    assert kwargs["event_type"] == "core_restarted"
    assert kwargs["project_id"] is None
    assert kwargs["incident_key"] == restart["id"]
    message = kwargs["body_text"]
    for expected in ("scheduler", "-9", "2026-09-28T10:00:00+00:00", "Restart duration:",
                     "job_attempts_failed", "2"):
        assert expected in message
    assert len(logs) == 2
    assert logs[0][2:4] == ("sent", 1)
    assert logs[1][2:4] == ("no_route", 0)
    assert logs[0][4]["restart_duration_seconds"] >= 0
    assert datetime.fromisoformat(logs[0][4]["exited_at"]).tzinfo == timezone.utc
    assert "No core_restarted route configured" in caplog.text


@pytest.mark.asyncio
async def test_delivery_failure_does_not_stop_other_tenants(monkeypatch):
    record = {"id": "c172feda-73e6-4f72-8371-f1a38d23aa3b", "process": "gateway",
              "exit_code": 137, "exited_at": "2026-09-28T10:00:00+00:00", "cleaned": {},
              "alert_pending": True}
    async def last(): return record
    async def tenants(): return ["broken", "healthy"]
    async def claim(_restart_id, _tenant): return True
    statuses = []
    async def log(_restart_id, tenant, status, _sent, _detail): statuses.append((tenant, status))
    async def db_for(tenant):
        if tenant == "broken":
            raise RuntimeError("sender unavailable")
        db = make_mock_db()
        result = MagicMock()
        result.scalar_one_or_none.return_value = "route-id"
        db.execute = AsyncMock(return_value=result)
        yield db
    monkeypatch.setattr(core_restart, "last_restart", last)
    monkeypatch.setattr(core_restart, "active_tenant_slugs", tenants)
    monkeypatch.setattr(core_restart, "_claim_alert", claim)
    monkeypatch.setattr(core_restart, "_log_alert", log)
    monkeypatch.setattr(core_restart, "_complete_alert", AsyncMock(return_value=False))
    monkeypatch.setattr(core_restart, "_finish_tenant_alert", AsyncMock(return_value=False))
    monkeypatch.setattr(core_restart, "get_tenant_db", db_for)
    dispatch = AsyncMock(return_value=1)
    monkeypatch.setattr(core_restart, "dispatch_alert", dispatch)
    await core_restart.send_core_restarted_alerts()
    assert statuses == [("broken", "failed"), ("healthy", "sent")]
    dispatch.assert_awaited_once()
