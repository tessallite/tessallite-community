"""Tests for the system settings API.

Covers:
  - GET /system/settings returns one item per registered system key
  - PUT /system/settings/{key} validates input and rejects unknown keys
  - PUT rejects bootstrap (env-only) keys
  - GET /system/settings/bootstrap masks sensitive values
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.dialects.postgresql import Insert
from sqlalchemy.engine import make_url

from shared.config import resolver
from shared.config.registry import surfaced_for_level
from shared.config.settings import get_settings
from shared.db.models import SystemSetting
from shared.db.session import get_system_db
from src.main import app
from src.auth.middleware import CurrentUser, require_system_admin

pytestmark = pytest.mark.unit


def _system_admin() -> CurrentUser:
    return CurrentUser(
        user_id="sysadmin@example.com",
        tenant_id="_system",
        email="sysadmin@example.com",
        role="system_admin",
    )


def _mock_system_db(scalar_value=None):
    db = AsyncMock()
    stored = {}

    async def execute(statement):
        if isinstance(statement, Insert) and statement.table.name == SystemSetting.__tablename__:
            values = statement.compile().params
            if "updated_by" in values:
                stored[values["key"]] = values["value_json"]
            else:
                stored.setdefault(values["key"], None)
        result = MagicMock()
        result.scalar_one_or_none.return_value = scalar_value
        result.__iter__.return_value = iter(stored.items())
        return result

    db.execute = AsyncMock(side_effect=execute)
    db.commit = AsyncMock()
    db.add = MagicMock()
    return db


@pytest.fixture
def admin_client(monkeypatch):
    async def database():
        yield _mock_system_db()

    monkeypatch.setitem(app.dependency_overrides, get_system_db, database)
    monkeypatch.setitem(app.dependency_overrides, require_system_admin, _system_admin)


@pytest.fixture
async def http_client(admin_client, monkeypatch):
    monkeypatch.setattr(resolver, "_cache", resolver._ScopeCache())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        yield ac


# ---------------------------------------------------------------------------
# GET /system/settings
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_returns_every_surfaced_system_key(http_client, monkeypatch):
    """The settings API supplies the editable cache controls (Bug-17835, Bug-13651, Bug-13645)."""
    from src.api import system_settings

    mock_db = _mock_system_db(None)

    async def _gen():
        yield mock_db

    monkeypatch.setitem(app.dependency_overrides, system_settings.get_system_db, _gen)
    resp = await http_client.get("/api/v1/system/settings")

    assert resp.status_code == 200
    body = resp.json()
    keys_returned = {it["key"] for it in body["items"]}
    expected = {d.key for d in surfaced_for_level("system")}
    assert keys_returned == expected
    # Sanity: legacy/operational keys must not leak into the public listing.
    assert "xmla.session_ttl_seconds" not in keys_returned
    assert "llm.provider_endpoints" not in keys_returned
    assert "source_db.fallback_host" not in keys_returned

    fixture_path = (
        Path(__file__).resolve().parents[3] / "frontend/src/pages/systemCacheSettings.fixture.json"
    )
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    fields = ("type", "ui_group", "ui_control", "env_var", "restart_required")
    actual_controls = {
        item["key"]: tuple(item[field] for field in fields)
        for item in body["items"]
        if item["section"] == "Query router caches"
    }
    frontend_controls = {
        item["key"]: tuple(item[field] for field in fields)
        for item in fixture["items"]
    }
    assert actual_controls == frontend_controls


# ---------------------------------------------------------------------------
# PUT /system/settings/{key}
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_put_unknown_key_returns_404(http_client):
    resp = await http_client.put(
        "/api/v1/system/settings/totally.not.a.key",
        json={"value": 1},
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_put_invalid_value_returns_400(http_client):
    resp = await http_client.put(
        "/api/v1/system/settings/auth.jwt_expire_minutes",
        json={"value": -1},
    )
    assert resp.status_code == 400
    assert "positive integer" in resp.text


@pytest.mark.asyncio
async def test_put_env_var_key_returns_400(http_client):
    """meta.bootstrap_env_view is read-only — setting it must be rejected."""
    resp = await http_client.put(
        "/api/v1/system/settings/meta.bootstrap_env_view",
        json={"value": {}},
    )
    assert resp.status_code == 400
    assert "read-only" in resp.text


# ---------------------------------------------------------------------------
# GET /system/settings/bootstrap
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_bootstrap_masks_secrets(http_client, monkeypatch):
    public_url = "postgresql+asyncpg://database.invalid/system"
    configured = make_url(public_url).set(username="operator", password=uuid4().hex)
    monkeypatch.setattr(
        get_settings(), "SYSTEM_DATABASE_URL", configured.render_as_string(hide_password=False),
    )
    resp = await http_client.get("/api/v1/system/settings/bootstrap")
    assert resp.status_code == 200
    body = resp.json()

    by_name = {it["name"]: it for it in body}
    # Secrets must be masked
    assert "*****" in by_name["JWT_SECRET_KEY"]["value"]
    assert "*****" in by_name["CREDENTIAL_ENCRYPTION_KEY"]["value"]
    assert "*****" in by_name["SYSTEM_ADMIN_PASSWORD"]["value"]
    # Non-secrets are visible
    assert by_name["JDBC_PORT"]["sensitive"] is False
    assert by_name["JWT_ALGORITHM"]["value"] == "HS256"
    # DSN password is redacted but user/host visible
    assert "*****" in by_name["SYSTEM_DATABASE_URL"]["value"]
    masked = make_url(by_name["SYSTEM_DATABASE_URL"]["value"])
    assert (masked.username, masked.host, masked.database) == (
        configured.username, configured.host, configured.database,
    )
    assert masked.password == "*****"

    # Mail, directory sign-in and the shared limiter store (Bug-14657): what is
    # set is visible, their credentials are not.
    secret = uuid4().hex
    for name, value in (
        ("SMTP_HOST", "mail.invalid"), ("SMTP_PASSWORD", secret),
        ("LDAP_URL", "ldaps://directory.invalid"), ("LDAP_BIND_PASSWORD", secret),
        ("RATE_LIMIT_STORAGE_URI", f"redis://:{secret}@store.invalid:6379/0"),
    ):
        monkeypatch.setattr(get_settings(), name, value)
    monkeypatch.setattr(get_settings(), "SYSTEM_DATABASE_URL", public_url)
    response = await http_client.get("/api/v1/system/settings/bootstrap")
    assert response.status_code == 200
    values = {item["name"]: item["value"] for item in response.json()}
    assert values["SYSTEM_DATABASE_URL"] == public_url
    assert values["SMTP_HOST"] == "mail.invalid"
    assert values["LDAP_URL"] == "ldaps://directory.invalid"
    assert values["RATE_LIMIT_STORAGE_URI"] == "redis://:*****@store.invalid:6379/0"
    assert secret not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("key,value", [
    ("scheduler.ai_run_dispatch_max_attempts", 7),
    ("optimizer.ai_run_claim_grace_seconds", 180),
    ("query.statement_timeout_seconds", 17),
    pytest.param("result.cache_max_bytes", 134_217_728, id="result-cache-budget"),
    pytest.param("query.cache_pocket_parsed_sql_ttl_seconds", 600, id="routing-cache-lifetime"),
])
async def test_startup_snapshot_settings_report_restart(
    http_client, monkeypatch, key, value
):
    """Startup-only writes report a restart (Bug-6633, Bug-17835, Bug-13651, Bug-13645)."""
    from shared.config import bootstrap
    from src.api import system_settings

    db = _mock_system_db()

    async def system_db():
        yield db

    monkeypatch.setitem(app.dependency_overrides, system_settings.get_system_db, system_db)
    monkeypatch.setattr(bootstrap, "_SNAPSHOT", dict(bootstrap._SNAPSHOT))
    monkeypatch.setattr(bootstrap, "_EXPLICIT", dict(bootstrap._EXPLICIT))
    response = await http_client.put(
        f"/api/v1/system/settings/{key}", json={"value": value}
    )
    assert response.status_code == 200, response.text
    assert response.json()["restart_required"] is True
    db.commit.assert_awaited_once()
    listing = await http_client.get("/api/v1/system/settings")
    assert listing.status_code == 200, listing.text
    item = next(row for row in listing.json()["items"] if row["key"] == key)
    assert item["restart_required"] is True


@pytest.mark.asyncio
async def test_gateway_restart_metadata_does_not_delay_live_auth_setting(http_client, monkeypatch):
    """Bug-6633: gateway startup settings notify; local auth keeps applying live."""
    from shared.config import bootstrap
    from src.api import auth, system_settings

    db = _mock_system_db()

    async def system_db():
        yield db

    monkeypatch.setitem(app.dependency_overrides, system_settings.get_system_db, system_db)
    monkeypatch.setattr(bootstrap, "_SNAPSHOT", dict(bootstrap._SNAPSHOT))
    monkeypatch.setattr(bootstrap, "_EXPLICIT", dict(bootstrap._EXPLICIT))
    gateway = await http_client.put(
        "/api/v1/system/settings/rate_limit.per_minute", json={"value": 37}
    )
    assert gateway.status_code == 200, gateway.text
    assert gateway.json()["restart_required"] is True
    live = await http_client.put(
        "/api/v1/system/settings/auth.jwt_expire_minutes", json={"value": 43}
    )
    assert live.status_code == 200, live.text
    assert live.json()["restart_required"] is False
    assert auth._jwt_max_age_seconds() == 43 * 60
    assert db.commit.await_count == 2
    listing = await http_client.get("/api/v1/system/settings")
    assert listing.status_code == 200, listing.text
    flags = {item["key"]: item["restart_required"] for item in listing.json()["items"]}
    assert flags["rate_limit.per_minute"] is True
    assert flags["auth.jwt_expire_minutes"] is False


@pytest.mark.asyncio
async def test_viewer_gets_browser_defaults_without_admin_settings(http_client, monkeypatch):
    from shared.config import bootstrap
    from src.auth.middleware import get_current_user

    viewer = CurrentUser(user_id="viewer", email="viewer@example.com", tenant_id="tenant", role="viewer")
    monkeypatch.delitem(app.dependency_overrides, require_system_admin)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: viewer)
    monkeypatch.setattr(bootstrap, "_SNAPSHOT", {
        "frontend.endpoint_defaults": {"gateway_http_port": 9081, "private": 123},
        "frontend.api_base_overrides": {"agent_service": "/agent", "private": "internal"},
        "llm.model_name_suggestions": {"vendor": ["latest"]},
        "frontend.pivot_max_cells": 1234,
        "frontend.pivot_max_row_dims": 2,
        "frontend.pivot_max_column_dims": 4,
        "auth.jwt_expire_minutes": 72,
    })
    response = await http_client.get("/api/v1/system/settings/browser-defaults")
    assert response.status_code == 200
    data = response.json()
    assert data["endpointDefaults"]["gateway_http_port"] == 9081
    assert data["endpointDefaults"]["gateway_jdbc_port"] > 0
    assert data["apiBaseOverrides"]["agent_service"] == "/agent"
    assert "private" not in response.text and "auth.jwt_expire_minutes" not in response.text
    assert data["llmModelSuggestions"] == {"vendor": ["latest"]}
    assert (data["pivotMaxCells"], data["pivotMaxRowDims"], data["pivotMaxColumnDims"]) == (1234, 2, 4)
    assert (await http_client.get("/api/v1/system/settings")).status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(("key", "value"), [
    ("frontend.pivot_max_cells", 0),
    ("frontend.pivot_max_column_dims", 2**53),
    ("query.kpi_batch_timeout_seconds", -1),
    ("optimizer.glossary_batch_size", False),
    ("llm.anthropic_budget_model_prefixes", [""]),
    ("llm.anthropic_budget_model_prefixes", [None]),
    # Bug-13810: an unknown word never turns a protection off.
    ("query.standard_sql_functions_only", "enabled"),
])
async def test_invalid_browser_and_provider_limits_are_refused(http_client, key, value):
    response = await http_client.put(f"/api/v1/system/settings/{key}", json={"value": value})
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_model_prefix_array_survives_reload_and_rejected_object(http_client, monkeypatch):
    from shared.config import bootstrap

    db = _mock_system_db()

    async def system_db():
        yield db

    monkeypatch.setitem(app.dependency_overrides, get_system_db, system_db)
    monkeypatch.setattr(bootstrap, "_SNAPSHOT", dict(bootstrap._SNAPSHOT))
    monkeypatch.setattr(bootstrap, "_EXPLICIT", dict(bootstrap._EXPLICIT))
    key = "llm.anthropic_budget_model_prefixes"
    url = f"/api/v1/system/settings/{key}"
    prefixes = ["new-model-"]
    saved = await http_client.put(url, json={"value": prefixes})
    assert saved.status_code == 200, saved.text
    rejected = await http_client.put(url, json={"value": {"model": prefixes[0]}})
    assert rejected.status_code == 400 and "list of model prefixes" in rejected.text
    listing = await http_client.get("/api/v1/system/settings")
    item = next(row for row in listing.json()["items"] if row["key"] == key)
    assert item["type"] == "list[str]" and item["value"] == prefixes
