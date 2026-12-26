"""Tests for notification route API endpoints."""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import httpx

from src.main import app
from src.auth.middleware import CurrentUser, get_current_user
from tests.conftest import (
    TEST_PROJECT_ID,
    NOW,
    async_gen_from,
    make_mock_db,
)


def _make_route(
    *,
    project_id: uuid.UUID = TEST_PROJECT_ID,
    event_type: str = "schema_drift",
    channel_type: str = "email",
    channel_config: dict | None = None,
    enabled: bool = True,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        project_id=project_id,
        event_type=event_type,
        channel_type=channel_type,
        channel_config=(
            {"recipients": ["admin@test.com"]} if channel_config is None else channel_config
        ),
        enabled=enabled,
        created_at=NOW,
        updated_at=NOW,
    )


def _mock_db_with_routes(routes: list):
    db = make_mock_db()
    result = MagicMock()
    result.scalars.return_value.all.return_value = routes
    result.scalar_one_or_none.return_value = routes[0] if routes else None
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.fixture
def url():
    return f"/api/v1/projects/{TEST_PROJECT_ID}/notifications"


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_notification_routes(client, url):
    routes = [_make_route(), _make_route(event_type="sla_breach")]
    db = _mock_db_with_routes(routes)
    with patch("src.api.notifications.get_tenant_db", async_gen_from(db)):
        resp = await client.get(url)
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 2


@pytest.mark.asyncio
async def test_list_notification_routes_empty(client, url):
    db = _mock_db_with_routes([])
    with patch("src.api.notifications.get_tenant_db", async_gen_from(db)):
        resp = await client.get(url)
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_tenant_routes_require_tenant_admin(client):
    tenant_url = "/api/v1/tenant/notifications"
    body = {"event_type": "core_restarted", "channel_type": "in_app", "channel_config": {}}
    for method, path, payload in (
        ("get", tenant_url, None),
        ("get", tenant_url + "/event-types", None),
        ("get", tenant_url + "/deliveries", None),
        ("post", tenant_url, body),
        ("put", tenant_url + "/" + str(uuid.uuid4()), {"enabled": False}),
        ("delete", tenant_url + "/" + str(uuid.uuid4()), None),
        ("post", tenant_url + "/" + str(uuid.uuid4()) + "/test", None),
    ):
        response = await client.request(method.upper(), path, json=payload)
        assert response.status_code == 403

    # The fixture principal can hold a project modeller binding; that does not
    # confer the human tenant-admin role required by this tenant-wide API.

    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user_id="admin@test.com", tenant_id="test-tenant",
        email="admin@test.com", role="tenant_admin",
    )
    route = _make_route(project_id=None, event_type="core_restarted", channel_type="in_app",
                        channel_config={})
    db = _mock_db_with_routes([route])
    async def refresh(obj):
        obj.id = route.id
        obj.created_at = NOW
        obj.updated_at = NOW
    db.refresh = AsyncMock(side_effect=refresh)
    with (
        patch("src.api.notifications.get_tenant_db", async_gen_from(db)),
        patch("src.api.notifications.audit_required", new_callable=AsyncMock),
    ):
        catalog = await client.get(tenant_url + "/event-types")
        assert catalog.status_code == 200
        assert "core_restarted" in {item["value"] for item in catalog.json()}
        listed = await client.get(tenant_url)
        assert listed.status_code == 200
        assert listed.json()[0]["project_id"] is None
        created = await client.post(tenant_url, json=body)
        assert created.status_code == 201
        assert created.json()["channel_type"] == "in_app"
        assert created.json()["channel_config"] == {}
        updated = await client.put(tenant_url + "/" + str(route.id), json={"enabled": False})
        assert updated.status_code == 200
        with patch("src.api.notifications.audit", new_callable=AsyncMock) as audit:
            tested = await client.post(tenant_url + "/" + str(route.id) + "/test")
        assert tested.status_code == 200
        assert audit.await_args.kwargs["detail"]["project_id"] is None
        assert db.add.call_args.args[0].event_type == "test_alert"
        assert db.add.call_args.args[0].project_id is None
        deleted = await client.delete(tenant_url + "/" + str(route.id))
        assert deleted.status_code == 204
        assert db.delete.await_count == 1
        assert "notification_routes.project_id IS NULL" in str(db.execute.await_args.args[0])


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_notification_route(client, url):
    route = _make_route()
    db = make_mock_db()

    async def fake_refresh(obj):
        obj.id = route.id
        obj.created_at = route.created_at
        obj.updated_at = route.updated_at

    db.refresh = AsyncMock(side_effect=fake_refresh)

    with (
        patch("src.api.notifications.get_tenant_db", async_gen_from(db)),
        patch("src.api.notifications.audit_required", new_callable=AsyncMock) as mock_audit,
    ):
        resp = await client.post(url, json={
            "event_type": "schema_drift",
            "channel_type": "email",
            "channel_config": {"recipients": ["admin@test.com"]},
        })
    assert resp.status_code == 201
    mock_audit.assert_awaited_once()
    call_kwargs = mock_audit.call_args.kwargs
    assert call_kwargs["action"] == "notification_route.create"
    assert call_kwargs["severity"] == "warn"
    assert call_kwargs["actor_email"] == "user@example.com"
    assert call_kwargs["target_type"] == "notification_route"
    assert call_kwargs["detail"] == {
        "project_id": str(TEST_PROJECT_ID),
        "event_type": "schema_drift",
        "channel_type": "email",
        "enabled": True,
    }


@pytest.mark.asyncio
async def test_create_invalid_event_type(client, url):
    db = make_mock_db()
    with patch("src.api.notifications.get_tenant_db", async_gen_from(db)):
        resp = await client.post(url, json={
            "event_type": "invalid_type",
            "channel_type": "email",
            "channel_config": {"recipients": ["a@b.com"]},
        })
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_create_invalid_channel_type(client, url):
    db = make_mock_db()
    with patch("src.api.notifications.get_tenant_db", async_gen_from(db)):
        resp = await client.post(url, json={
            "event_type": "schema_drift",
            "channel_type": "telegram",
            "channel_config": {},
        })
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Event catalogue parity (F-022-02): the UI offers exactly what the API
# accepts — no KPI events the backend would 422 on.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_event_types_catalogue_matches_backend(client, url):
    from shared.alerting.dispatcher import EVENT_TYPES, TENANT_EVENT_TYPES
    resp = await client.get(f"{url}/event-types")
    assert resp.status_code == 200
    values = {e["value"] for e in resp.json()}
    assert values == set(EVENT_TYPES) - TENANT_EVENT_TYPES


@pytest.mark.asyncio
async def test_every_event_type_has_a_human_catalogue_label(client, url):
    """Bug-8114 F-2: ``_EVENT_LABELS.get(name, name)`` falls back to the raw
    event-type string, so a dispatcher EVENT_TYPES member with no entry in
    ``_EVENT_LABELS`` is silently invisible in THIS test (values still match)
    but renders the raw machine name (e.g. "pocket_refresh_failure" instead
    of "Pocket Refresh Failure") in the Alerts panel dropdown. Assert every
    label is an actual human label, not the value echoed back."""
    from shared.alerting.dispatcher import EVENT_TYPES, TENANT_EVENT_TYPES
    resp = await client.get(f"{url}/event-types")
    assert resp.status_code == 200
    by_value = {e["value"]: e["label"] for e in resp.json()}
    unlabelled = [v for v in EVENT_TYPES - TENANT_EVENT_TYPES if by_value.get(v) == v]
    assert not unlabelled, (
        f"EVENT_TYPES member(s) with no human label in _EVENT_LABELS "
        f"(notifications.py): {sorted(unlabelled)}"
    )


@pytest.mark.asyncio
async def test_catalogue_offers_no_kpi_events(client, url):
    resp = await client.get(f"{url}/event-types")
    values = {e["value"] for e in resp.json()}
    for kpi in ("kpi_threshold_breach", "kpi_status_change", "kpi_trend_alert"):
        assert kpi not in values


@pytest.mark.parametrize(
    "kpi_event",
    ["kpi_threshold_breach", "kpi_status_change", "kpi_trend_alert"],
)
@pytest.mark.asyncio
async def test_kpi_events_are_rejected(client, url, kpi_event):
    """A KPI event the UI used to offer must 422 — and is no longer offered,
    so the picker can never produce this request."""
    db = make_mock_db()
    with patch("src.api.notifications.get_tenant_db", async_gen_from(db)):
        resp = await client.post(url, json={
            "event_type": kpi_event,
            "channel_type": "email",
            "channel_config": {"recipients": ["a@b.com"]},
        })
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_update_notification_route_emits_audit(client, url):
    route = _make_route()
    db = _mock_db_with_routes([route])

    with (
        patch("src.api.notifications.get_tenant_db", async_gen_from(db)),
        patch("src.api.notifications.audit_required", new_callable=AsyncMock) as mock_audit,
    ):
        resp = await client.put(f"{url}/{route.id}", json={
            "channel_type": "in_app",
            "channel_config": {},
            "enabled": False,
        })
    assert resp.status_code == 200
    mock_audit.assert_awaited_once()
    call_kwargs = mock_audit.call_args.kwargs
    assert call_kwargs["action"] == "notification_route.update"
    assert call_kwargs["severity"] == "warn"
    assert call_kwargs["target_id"] == route.id
    assert call_kwargs["detail"]["project_id"] == str(TEST_PROJECT_ID)
    assert call_kwargs["detail"]["channel_type"] == "in_app"
    assert call_kwargs["detail"]["enabled"] is False
    assert call_kwargs["detail"]["fields"] == [
        "channel_type",
        "channel_config",
        "enabled",
    ]


# ---------------------------------------------------------------------------
# Audit hygiene: channel_config (recipient addresses) must never appear in the
# emitted audit detail — on create, update, or delete.
# ---------------------------------------------------------------------------

_PRIVATE_RECIPIENT = "private.person@test.com"


def _assert_no_secret_in_detail(detail: dict) -> None:
    """The whole audit detail blob must not carry channel_config or its value."""
    assert "channel_config" not in detail
    assert _PRIVATE_RECIPIENT not in repr(detail)


@pytest.mark.asyncio
async def test_create_audit_excludes_channel_config_secret(client, url):
    route = _make_route(
        channel_type="email",
        channel_config={"recipients": [_PRIVATE_RECIPIENT]},
    )
    db = make_mock_db()

    async def fake_refresh(obj):
        obj.id = route.id
        obj.created_at = route.created_at
        obj.updated_at = route.updated_at

    db.refresh = AsyncMock(side_effect=fake_refresh)

    with (
        patch("src.api.notifications.get_tenant_db", async_gen_from(db)),
        patch("src.api.notifications.audit_required", new_callable=AsyncMock) as mock_audit,
    ):
        resp = await client.post(url, json={
            "event_type": "schema_drift",
            "channel_type": "email",
            "channel_config": {"recipients": [_PRIVATE_RECIPIENT]},
        })
    assert resp.status_code == 201
    mock_audit.assert_awaited_once()
    _assert_no_secret_in_detail(mock_audit.call_args.kwargs["detail"])


@pytest.mark.asyncio
async def test_update_audit_excludes_channel_config_secret(client, url):
    route = _make_route()
    db = _mock_db_with_routes([route])

    with (
        patch("src.api.notifications.get_tenant_db", async_gen_from(db)),
        patch("src.api.notifications.audit_required", new_callable=AsyncMock) as mock_audit,
    ):
        resp = await client.put(f"{url}/{route.id}", json={
            "channel_type": "email",
            "channel_config": {"recipients": [_PRIVATE_RECIPIENT]},
            "enabled": True,
        })
    assert resp.status_code == 200
    mock_audit.assert_awaited_once()
    detail = mock_audit.call_args.kwargs["detail"]
    # ``channel_config`` is named in the changed-fields list (the fact that it
    # changed is auditable) but its VALUE must never be recorded.
    assert "channel_config" in detail.get("fields", [])
    _assert_no_secret_in_detail(detail)


@pytest.mark.asyncio
async def test_delete_audit_excludes_channel_config_secret(client, url):
    route = _make_route(
        channel_type="email",
        channel_config={"recipients": [_PRIVATE_RECIPIENT]},
    )
    db = _mock_db_with_routes([route])
    with (
        patch("src.api.notifications.get_tenant_db", async_gen_from(db)),
        patch("src.api.notifications.audit_required", new_callable=AsyncMock) as mock_audit,
    ):
        resp = await client.delete(f"{url}/{route.id}")
    assert resp.status_code == 204
    mock_audit.assert_awaited_once()
    _assert_no_secret_in_detail(mock_audit.call_args.kwargs["detail"])


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_delete_notification_route(client, url):
    route = _make_route()
    db = _mock_db_with_routes([route])
    with (
        patch("src.api.notifications.get_tenant_db", async_gen_from(db)),
        patch("src.api.notifications.audit_required", new_callable=AsyncMock) as mock_audit,
    ):
        resp = await client.delete(f"{url}/{route.id}")
    assert resp.status_code == 204
    mock_audit.assert_awaited_once()
    call_kwargs = mock_audit.call_args.kwargs
    assert call_kwargs["action"] == "notification_route.delete"
    assert call_kwargs["severity"] == "warn"
    assert call_kwargs["target_id"] == route.id
    assert call_kwargs["detail"]["project_id"] == str(TEST_PROJECT_ID)
    assert call_kwargs["detail"]["event_type"] == route.event_type


@pytest.mark.asyncio
async def test_delete_not_found(client, url):
    db = make_mock_db()
    with (
        patch("src.api.notifications.get_tenant_db", async_gen_from(db)),
        patch("src.api.notifications.audit_required", new_callable=AsyncMock) as mock_audit,
    ):
        resp = await client.delete(f"{url}/{uuid.uuid4()}")
    assert resp.status_code == 404
    mock_audit.assert_not_awaited()


# ---------------------------------------------------------------------------
# Test send
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_test_send_email(client, url):
    db = make_mock_db()
    with (
        patch("src.api.notifications.get_tenant_db", async_gen_from(db)),
        patch("shared.alerting.smtp_sender.send_email", new_callable=AsyncMock) as mock_send,
    ):
        resp = await client.post(f"{url}/test", json={
            "event_type": "schema_drift",
            "channel_type": "email",
            "channel_config": {"recipients": ["admin@test.com"]},
        })
    assert resp.status_code == 200
    assert resp.json()["status"] == "sent"
    mock_send.assert_awaited_once()


@pytest.mark.asyncio
async def test_test_send_in_app_records_a_test_alert(client, url):
    """Bug-10446: an in-app test-send records a test alert the Alerts panel lists."""
    from shared.db.models import NotificationDelivery

    db = make_mock_db()
    added: list = []
    db.add = MagicMock(side_effect=added.append)
    with patch("src.api.notifications.get_tenant_db", async_gen_from(db)):
        resp = await client.post(f"{url}/test", json={
            "event_type": "refresh_failure",
            "channel_type": "in_app",
            "channel_config": {},
        })
    assert resp.status_code == 200
    assert resp.json()["status"] == "sent"
    records = [o for o in added if isinstance(o, NotificationDelivery)]
    assert len(records) == 1
    assert records[0].channel_type == "in_app"
    assert records[0].status == "sent"
    assert records[0].project_id == TEST_PROJECT_ID
    assert records[0].subject == "Test Alert"


@pytest.mark.asyncio
async def test_slack_channel_is_rejected(client, url):
    """Bug-10446: Slack is no longer a Tessallite alert channel."""
    db = make_mock_db()
    with patch("src.api.notifications.get_tenant_db", async_gen_from(db)):
        resp = await client.post(url, json={
            "event_type": "refresh_failure",
            "channel_type": "slack",
            "channel_config": {"webhook_url": "https://example.invalid/hook"},
        })
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_test_send_email_no_recipients(client, url):
    db = make_mock_db()
    with patch("src.api.notifications.get_tenant_db", async_gen_from(db)):
        resp = await client.post(f"{url}/test", json={
            "event_type": "schema_drift",
            "channel_type": "email",
            "channel_config": {"recipients": []},
        })
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Bug-5277: partial update sends channel_config without channel_type
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_partial_update_channel_config_without_channel_type_is_validated(
    client, url,
):
    """Bug-5277: a PUT that sends only channel_config (no channel_type) must
    still be validated against the persisted channel_type. Before the fix
    the validation was skipped because effective_channel_type was None.

    Scenario: the persisted route has channel_type='email'. The partial
    update sends an empty recipients list in channel_config but omits
    channel_type. The API must reject with 422 (email requires non-empty
    recipients), not silently accept.
    """
    route = _make_route(
        channel_type="email",
        channel_config={"recipients": ["admin@test.com"]},
    )
    db = _mock_db_with_routes([route])

    with (
        patch("src.api.notifications.get_tenant_db", async_gen_from(db)),
        patch("src.api.notifications.audit_required", new_callable=AsyncMock),
    ):
        resp = await client.put(f"{url}/{route.id}", json={
            # No channel_type -- partial update
            "channel_config": {"recipients": []},
        })

    # Must be rejected: empty recipients for an email route.
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_partial_update_channel_type_without_channel_config_is_validated(
    client, url,
):
    """Bug-6016 (found on Bug-5999 re-review): the mirror of Bug-5277 -- a PUT
    that changes channel_type WITHOUT resending channel_config must still be
    validated. Before the fix this was skipped entirely, because validation
    only ran when channel_config was provided. The route's config never
    changes when channel_config is omitted, so switching channel_type alone
    would leave an email-typed route carrying its old in-app config
    (no recipients) -- silently dropped by the dispatcher at send
    time instead of rejected at save time.
    """
    route = _make_route(channel_type="in_app", channel_config={})
    db = _mock_db_with_routes([route])

    with (
        patch("src.api.notifications.get_tenant_db", async_gen_from(db)),
        patch("src.api.notifications.audit_required", new_callable=AsyncMock),
    ):
        resp = await client.put(f"{url}/{route.id}", json={
            # No channel_config -- the persisted in-app config has no
            # recipients, so switching to email must be rejected.
            "channel_type": "email",
        })

    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_partial_update_channel_type_resent_unchanged_without_config_still_valid(
    client, url,
):
    """Redundantly resending the SAME channel_type without channel_config
    must not be rejected -- the persisted config is already valid for that
    channel_type, so nothing about the effective config actually changed."""
    route = _make_route(
        channel_type="email",
        channel_config={"recipients": ["admin@test.com"]},
    )
    db = _mock_db_with_routes([route])

    with (
        patch("src.api.notifications.get_tenant_db", async_gen_from(db)),
        patch("src.api.notifications.audit_required", new_callable=AsyncMock),
    ):
        resp = await client.put(f"{url}/{route.id}", json={
            "channel_type": "email",
            "enabled": False,
        })

    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_test_notification_route_in_app(client, url):
    """A saved in-app route test-sends by recording a test alert."""
    route = _make_route(channel_type="in_app", channel_config={})
    db = _mock_db_with_routes([route])
    with patch("src.api.notifications.get_tenant_db", async_gen_from(db)):
        resp = await client.post(f"{url}/{route.id}/test")
    assert resp.status_code == 200
    assert resp.json()["status"] == "sent"
    assert db.add.called


@pytest.mark.asyncio
async def test_test_notification_route_not_found(client, url):
    db = make_mock_db()
    with patch("src.api.notifications.get_tenant_db", async_gen_from(db)):
        resp = await client.post(f"{url}/{uuid.uuid4()}/test")
    assert resp.status_code == 404
