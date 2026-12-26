"""Settings HTTP routes, committed audit records, and consumers on PostgreSQL."""
from __future__ import annotations

import asyncio
import importlib.util
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from shared.audit import system as system_log
from shared.audit.logger import audit
from shared.audit.purge import purge_audit_events, purge_query_logs
from shared.config import bootstrap, resolver
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    AuditEvent,
    Model,
    ModelSetting,
    Project,
    ProjectSetting,
    QueryLog,
    SystemAuditEvent,
    SystemSetting,
    SystemSettingsLoad,
    TenantSetting,
)
from src.api import audit as audit_api
from src.api import auth, model_settings, project_settings, system_settings, tenants
from src.auth.middleware import CurrentUser, get_current_user

from .test_versioning_consistency_db import _DB_URL, _isolated_schema, _seed_model

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="TESSALLITE_VERSIONING_DB_URL required"),
]

_OPERATOR = "operator@example.test"
_TENANT = "settings-test"
_SYSTEM = "/api/v1/system/settings"
_AUDIT = f"/api/v1/tenants/{_TENANT}/audit-settings"


@pytest.fixture
async def settings_app(monkeypatch):
    # The fixture creates translated system tables in this tenant namespace.
    # Use a disposable schema because pooled tenant schemas are reset only for
    # the tenant tables they own.
    async with _isolated_schema(tables=(
        "projects", "project_settings", "tenant_settings", "audit_events",
        "query_logs", "route_logs", "model_settings",
    )) as (factory, schema):
        engine = factory.kw["bind"].execution_options(schema_translate_map={"tess_system": schema})
        async with engine.begin() as conn:
            for table in (SystemSetting, SystemSettingsLoad, SystemAuditEvent):
                await conn.run_sync(table.__table__.create)
        db_factory = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(system_log, "_AUDIT_TABLE_QUALIFIED", f"{schema}.system_audit_events")
        monkeypatch.setattr(system_log, "_VERSION_TABLE_QUALIFIED", f"{schema}.alembic_version_system")
        monkeypatch.setattr(bootstrap, "_SNAPSHOT", {})
        monkeypatch.setattr(bootstrap, "_EXPLICIT", {})
        monkeypatch.setattr(bootstrap, "_LOADED", False)
        monkeypatch.setattr(bootstrap, "_refresh_lock", asyncio.Lock())

        async def db_dependency():
            async with db_factory() as db:
                yield db

        tenant_sessions = []

        async def tenant_db(tenant_id):
            assert tenant_id == _TENANT
            async for db in db_dependency():
                tenant_sessions.append(db)
                yield db

        async def ignore_delivery(*args):
            pass

        monkeypatch.setattr(tenants, "get_tenant_maintenance_db", tenant_db)
        monkeypatch.setattr(project_settings, "get_tenant_db", tenant_db)
        monkeypatch.setattr(project_settings, "emit_webhook", ignore_delivery)
        monkeypatch.setattr(model_settings, "get_tenant_db", tenant_db)
        monkeypatch.setattr(model_settings, "emit_webhook", ignore_delivery)
        app = FastAPI()
        monkeypatch.setattr(audit_api, "get_system_db", db_dependency)
        for api in (audit_api, system_settings, tenants, project_settings, model_settings):
            app.include_router(api.router, prefix="/api/v1")
        app.dependency_overrides[system_settings.get_system_db] = db_dependency
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            _OPERATOR, "__system__", _OPERATOR, "system_admin",
        )
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://model-service.test",
        ) as client:
            try:
                yield client, db_factory, app
            finally:
                # A route that fails inside ``async for get_tenant_db`` leaves
                # its session to the generator finalizer; close it here so its
                # locks cannot block dropping the schema.
                for db in tenant_sessions:
                    await db.close()


async def test_system_settings_commit_audit_history_in_write_order(settings_app):
    """Bug-13550, Bug-13552."""
    client, factory, _ = settings_app
    key = "scheduler.retirement_hour"
    refused = await client.put(f"{_SYSTEM}/{key}", json={"value": 30})
    assert refused.status_code == 400

    values = (21, 23)
    responses = await asyncio.gather(*(
        client.put(f"{_SYSTEM}/{key}", json={"value": value}) for value in values
    ))
    assert all(response.status_code == 200 for response in responses)
    assert all(response.json()["restart_required"] for response in responses)
    reset = await client.put(f"{_SYSTEM}/{key}", json={"value": None})
    assert reset.status_code == 200, reset.text
    async with factory() as db:
        events = (await db.scalars(select(SystemAuditEvent))).all()
        transitions = {event.detail["before"]: event.detail["after"] for event in events}
        first = transitions[3]
        second = transitions[first]
        assert {first, second} == set(values)
        assert transitions[second] == 3
        assert len(events) == 3
        assert all(event.actor_email == _OPERATOR and event.target_name == key for event in events)
        assert (await db.get(SystemSetting, key)).value_json is None


def _replica_config(monkeypatch):
    """Give the reader its own process-local settings state and TTL clock."""
    modules = []
    for module in (bootstrap, resolver):
        spec = importlib.util.spec_from_file_location(f"replica_{module.__name__}", module.__file__)
        assert spec and spec.loader
        replica_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(replica_module)
        modules.append(replica_module)
    replica, reader = modules
    reader.bootstrap = replica
    monkeypatch.setattr(reader, "time", SimpleNamespace(monotonic=lambda: 100.0))
    return replica, reader


async def test_settings_reach_running_service_snapshots_and_keep_restart_values(settings_app, monkeypatch):
    """Bug-13551, Bug-17795."""
    client, factory, _ = settings_app
    from shared.db import session

    replica, reader = _replica_config(monkeypatch)
    serving_key = "query.derived_expression_serving_enabled"
    pocket_key = "pocket.max_rows"
    restart_key = "scheduler.ai_run_dispatch_max_attempts"
    initial = await client.put(f"{_SYSTEM}/{serving_key}", json={"value": True})
    assert initial.status_code == 200, initial.text
    async with factory.begin() as db:
        model_id = await _seed_model(db)
        await acquire_model_definition_lock(db, model_id)
        db.add(ModelSetting(model_id=model_id, key=pocket_key, value_json=75))
    async with factory() as db:
        assert await reader.get_setting(serving_key, system_session=db) is True
        assert await reader.get_setting(pocket_key, system_session=db) == 5000
        await replica.refresh_system_snapshot(session=db)
        await resolver.record_settings_load(db, "scheduler", dict(replica._SNAPSHOT))
    assert replica.system_snapshot_get("query.standard_sql_functions_only") is True
    assert replica.system_snapshot_get("optimizer.ai_run_max_seconds") == 3600

    for key, value, requires_restart in (
        (serving_key, False, False),
        ("query.standard_sql_functions_only", False, False),
        ("optimizer.ai_run_max_seconds", 90, False),
        ("auth.jwt_expire_minutes", "43", False),
        ("rate_limit.per_minute", 37, True),
        (restart_key, 7, True),
        ("optimizer.ai_run_claim_grace_seconds", 180, True),
        ("query.statement_timeout_seconds", 17, True),
    ):
        changed = await client.put(f"{_SYSTEM}/{key}", json={"value": value})
        assert changed.status_code == 200, changed.text
        assert changed.json()["restart_required"] is requires_restart
    async with factory() as db:
        await resolver.set_setting(pocket_key, 8000, actor=_OPERATOR, system_session=db)
    assert auth._jwt_max_age_seconds() == 43 * 60
    listing = await client.get(_SYSTEM)
    assert listing.status_code == 200, listing.text
    items = {item["key"]: item for item in listing.json()["items"]}
    assert items["rate_limit.per_minute"]["restart_required"] is True
    assert items["rate_limit.per_minute"]["value"] == 37
    assert items["auth.jwt_expire_minutes"]["restart_required"] is False

    # The running replica observes the committed DB rows through its lifespan
    # reader. Synchronize with the real refresh completing, independent of wall time.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(session, "SystemSessionLocal", factory)
        patch.setattr(replica, "_REFRESH_INTERVAL_SECONDS", 0)
        refreshed = asyncio.Event()
        reload_snapshot = replica.refresh_system_snapshot

        async def observe_refresh(**kwargs):
            await reload_snapshot(**kwargs)
            refreshed.set()

        patch.setattr(replica, "refresh_system_snapshot", observe_refresh)
        async with replica.keep_system_snapshot_current():
            await asyncio.wait_for(refreshed.wait(), 2)
            assert replica.system_snapshot_get("query.standard_sql_functions_only") is False
            assert replica.system_snapshot_get("optimizer.ai_run_max_seconds") == 90
            assert replica.system_snapshot_get("rate_limit.per_minute") == 37
            assert replica.system_snapshot_get(serving_key) is False
            assert replica.system_snapshot_get(restart_key) == 5
            async with factory() as db:
                assert await reader.get_setting(serving_key, system_session=db) is False
                assert await reader.get_setting(restart_key, system_session=db) == 5
                assert await reader.get_setting(pocket_key, system_session=db) == 8000
                assert await reader.get_setting(
                    pocket_key, system_session=db, tenant_session=db, model_id=model_id,
                ) == 75
        # Bug-13809: a change waits until the services that use it start again.
        # The optimizer and the gateway, which own the other two changed
        # settings, never recorded a start here, so nothing waits for them.
        pending = {row["setting_key"]: row for row in (await client.get(f"{_SYSTEM}/restart-pending")).json()}
        assert set(pending) == {restart_key, "query.statement_timeout_seconds"}
        assert pending[restart_key]["services"] == ["scheduler"]
        assert pending[restart_key]["written_by"] == _OPERATOR
        await client.put(f"{_SYSTEM}/query.statement_timeout_seconds", json={"value": None})
        still_pending = (await client.get(f"{_SYSTEM}/restart-pending")).json()
        assert [row["setting_key"] for row in still_pending] == [restart_key]
        assert bootstrap.system_snapshot_get(restart_key) == 5
        await replica.refresh_system_snapshot(service="scheduler")
        assert replica.system_snapshot_get(restart_key) == 7
        assert (await client.get(f"{_SYSTEM}/restart-pending")).json() == []
        async with factory() as db:
            assert await reader.get_setting(restart_key, system_session=db) == 7

        for key in (serving_key, "query.standard_sql_functions_only"):
            reset = await client.put(f"{_SYSTEM}/{key}", json={"value": None})
            assert reset.status_code == 200, reset.text
        async with factory() as failing_db:
            with pytest.MonkeyPatch.context() as failure:
                failure.setattr(failing_db, "execute", AsyncMock(side_effect=SQLAlchemyError("unavailable")))
                await replica.refresh_system_snapshot(live_only=True, session=failing_db)
        assert replica.system_snapshot_get(serving_key) is False
        async with factory() as db:
            assert await reader.get_setting(serving_key, system_session=db) is False

        await replica.refresh_system_snapshot(live_only=True)
        assert replica.system_snapshot_get("query.standard_sql_functions_only") is True
        assert replica.system_snapshot_get_explicit("query.standard_sql_functions_only") is None
        assert replica.system_snapshot_get(serving_key) is True
        assert replica.system_snapshot_get_explicit(serving_key) is None
        async with factory() as db:
            assert await reader.get_setting(serving_key, system_session=db) is True


async def test_in_flight_system_read_yields_to_the_published_snapshot(settings_app, monkeypatch):
    """Bug-13551, Bug-17795."""
    client, factory, _ = settings_app
    replica, reader = _replica_config(monkeypatch)
    key = "query.derived_expression_serving_enabled"
    initial = await client.put(f"{_SYSTEM}/{key}", json={"value": True})
    assert initial.status_code == 200, initial.text

    async with factory() as reader_db, factory() as refresh_db:
        fetched = asyncio.Event()
        release = asyncio.Event()
        execute = reader_db.execute

        async def hold_result(statement):
            result = await execute(statement)
            fetched.set()
            await release.wait()
            return result

        monkeypatch.setattr(reader_db, "execute", hold_result)
        in_flight = asyncio.create_task(reader.get_setting(key, system_session=reader_db))
        try:
            await asyncio.wait_for(fetched.wait(), 5)
            changed = await client.put(f"{_SYSTEM}/{key}", json={"value": False})
            assert changed.status_code == 200, changed.text
            await replica.refresh_system_snapshot(live_only=True, session=refresh_db)
            release.set()
            assert await in_flight is False
            assert await reader.get_setting(key, system_session=refresh_db) is False
        finally:
            if not in_flight.done():
                in_flight.cancel()
            await asyncio.gather(in_flight, return_exceptions=True)


async def test_failed_startup_load_gives_both_readers_one_value_until_a_full_load(settings_app, monkeypatch):
    """Bug-13551, Bug-17939."""
    client, factory, _ = settings_app
    replica, reader = _replica_config(monkeypatch)
    live_key = "query.standard_sql_functions_only"
    restart_key = "query.statement_timeout_seconds"
    for key, value in ((restart_key, 17), (live_key, False)):
        changed = await client.put(f"{_SYSTEM}/{key}", json={"value": value})
        assert changed.status_code == 200, changed.text
    async with factory() as failing_db:
        with pytest.MonkeyPatch.context() as failure:
            failure.setattr(failing_db, "execute", AsyncMock(side_effect=SQLAlchemyError("unavailable")))
            await replica.refresh_system_snapshot(session=failing_db)

    async with factory() as db:
        await replica.refresh_system_snapshot(live_only=True, session=db)
        assert replica.system_snapshot_get(live_key) is False
        assert await reader.get_setting(live_key, system_session=db) is False
        assert replica.system_snapshot_get(restart_key) == 120
        assert await reader.get_setting(restart_key, system_session=db) == 120

    changed = await client.put(f"{_SYSTEM}/{restart_key}", json={"value": 19})
    assert changed.status_code == 200, changed.text
    monkeypatch.setattr(reader, "time", SimpleNamespace(monotonic=lambda: 10_000.0))
    async with factory() as db:
        await replica.refresh_system_snapshot(live_only=True, session=db)
        assert replica.system_snapshot_get(restart_key) == 120
        assert await reader.get_setting(restart_key, system_session=db) == 120
        await replica.refresh_system_snapshot(session=db)
        assert replica.system_snapshot_get(restart_key) == 19
        assert await reader.get_setting(restart_key, system_session=db) == 19


async def test_system_setting_rolls_back_when_audit_is_unavailable(settings_app):
    """Bug-13552."""
    client, factory, _ = settings_app
    async with factory.begin() as db:
        await db.execute(text("ALTER TABLE system_audit_events ADD CHECK (false)"))
    key = "scheduler.retirement_hour"
    response = await client.put(f"{_SYSTEM}/{key}", json={"value": 20})
    assert response.status_code == 500
    async with factory() as db:
        assert await db.get(SystemSetting, key) is None


async def test_failed_informational_event_preserves_caller_transaction(settings_app):
    _, factory, _ = settings_app
    async with factory.begin() as db:
        db.add(TenantSetting(key="audit.log_level", value_json="info"))
        # PostgreSQL rejects a NUL in a text field during the event flush.
        assert await audit(db, action="invalid\x00event", severity="info") is None
        await audit(db, action="model.read", severity="info")
    async with factory() as db:
        assert await db.scalar(select(TenantSetting.value_json)) == "info"
        assert (await db.scalars(select(AuditEvent.action))).all() == ["model.read"]


async def test_informational_event_does_not_hide_failed_business_write(settings_app):
    _, factory, _ = settings_app
    async with factory() as db:
        db.add(TenantSetting(key="bad\x00key", value_json="info"))
        with pytest.raises(SQLAlchemyError):
            await audit(db, action="model.read", severity="info")


async def test_tenant_log_settings_drive_audit_and_both_cleanup_policies(settings_app):
    """Bug-13619."""
    client, factory, app = settings_app
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        _OPERATOR, _TENANT, _OPERATOR, "tenant_admin",
    )
    assert (await client.get(_AUDIT)).status_code == 403
    assert (await client.put(f"{_AUDIT}/audit.log_level", json={"value": "off"})).status_code == 403
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        _OPERATOR, "__system__", _OPERATOR, "system_admin",
    )

    old = datetime.now(timezone.utc) - timedelta(days=45)
    async with factory.begin() as db:
        db.add(TenantSetting(key="audit.log_level", value_json={"value": "warn"}))
        db.add(AuditEvent(action="model.read", severity="info", timestamp=old))
        db.add(QueryLog(
            protocol="rest", raw_query="SELECT 1", query_fingerprint="example",
            route_type="source", created_at=old,
        ))
    result = await client.get(_AUDIT)
    assert result.status_code == 200, result.text
    assert {item["key"]: item["value"] for item in result.json()["items"]} == {
        "audit.log_level": "warn", "audit.retention_days": 365, "query_log.retention_days": 90,
    }
    assert (await client.put(f"{_AUDIT}/audit.retention_days", json={"value": 29})).status_code == 400

    for key, value in (
        ("audit.log_level", "off"), ("audit.retention_days", 30), ("query_log.retention_days", 0),
    ):
        changed = await client.put(f"{_AUDIT}/{key}", json={"value": value})
        assert changed.status_code == 200, changed.text
    async with factory() as db:
        assert await audit(db, action="model.read", severity="info") is None
        assert await purge_audit_events(db, job="scheduler") == 1
        assert await purge_query_logs(db) == 0
        assert len((await db.scalars(select(QueryLog))).all()) == 1
        audit_events = (await db.scalars(select(AuditEvent).where(
            AuditEvent.action == "settings.update",
        ))).all()
        assert {event.target_name: event.detail for event in audit_events} == {
            "audit.log_level": {"before": "warn", "after": "off"},
            "audit.retention_days": {"before": 365, "after": 30},
            "query_log.retention_days": {"before": 90, "after": 0},
        }
    changed = await client.put(f"{_AUDIT}/query_log.retention_days", json={"value": 10**10})
    assert changed.status_code == 200, changed.text
    async with factory() as db:
        assert await purge_query_logs(db) == 0

    changed = await client.put(f"{_AUDIT}/query_log.retention_days", json={"value": 30})
    assert changed.status_code == 200, changed.text
    async with factory() as db:
        assert await purge_query_logs(db) == 1


async def test_project_and_model_overrides_and_resets_are_audited_with_the_previous_value(settings_app):
    """Bug-13552, Bug-17726."""
    client, factory, app = settings_app
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        _OPERATOR, _TENANT, _OPERATOR, "tenant_admin",
    )
    async with factory.begin() as db:
        project = Project(slug="settings", display_name="Settings")
        db.add(project)
        await db.flush()
        project_id = project.id
    key = "agent.judge_context_mode"
    path = f"/api/v1/projects/{project_id}/settings/{key}"
    for value in ("full", None):
        response = await client.put(path, json={"value": value})
        assert response.status_code == 200, response.text
    async with factory() as db:
        assert (await db.get(ProjectSetting, (project_id, key))).value_json is None
        events = (await db.scalars(select(AuditEvent))).all()
        assert len(events) == 2
        assert {event.detail["before"]: event.detail["after"] for event in events} == {None: "full", "full": None}
        assert all(event.actor_email == _OPERATOR and event.target_name == key for event in events)

    async with factory.begin() as db:
        model_id = await _seed_model(db)
        model_project_id = (await db.get(Model, model_id)).project_id
    model_key = "pocket.max_rows"
    model_path = f"/api/v1/projects/{model_project_id}/models/{model_id}/settings/{model_key}"
    for value in (750, None):
        response = await client.put(model_path, json={"value": value})
        assert response.status_code == 200, response.text
    async with factory() as db:
        assert (await db.get(ModelSetting, (model_id, model_key))).value_json is None
        events = (await db.scalars(select(AuditEvent).where(AuditEvent.target_type == "model_setting"))).all()
        assert len(events) == 2
        assert {event.detail["before"]: event.detail["after"] for event in events} == {None: 750, 750: None}
        assert all(
            event.actor_email == _OPERATOR and event.target_name == model_key
            and event.detail["model_id"] == str(model_id)
            for event in events
        )

    async with factory.begin() as db:
        await db.execute(text("ALTER TABLE audit_events ADD CHECK (false) NOT VALID"))
    refused = await client.put(model_path, json={"value": 900})
    assert refused.status_code == 500
    async with factory() as db:
        assert (await db.get(ModelSetting, (model_id, model_key))).value_json is None


async def test_system_audit_reader_is_separate_and_requires_a_system_session(settings_app):
    client, factory, app = settings_app
    path = "/api/v1/admin/system-audit-events"
    now = datetime.now(timezone.utc)
    async with factory() as db:
        db.add(AuditEvent(timestamp=now, action="tenant.only", severity="info"))
        db.add(SystemAuditEvent(timestamp=now, action="tenant.delete", tenant_slug="former",
                                actor_email=_OPERATOR, severity="warn", detail={"deleted": True}))
        await db.commit()

    page = await client.get(path, params={"action": "tenant.delete"})
    assert page.status_code == 200, page.text
    item, = page.json()["items"]
    assert item["tenant_slug"] == "former"
    assert item["detail"] == {"deleted": True}
    assert (await client.get(path + "/actions")).json() == ["tenant.delete"]
    exported = await client.get(path + "/export")
    assert exported.status_code == 200 and "former" in exported.text and "tenant.only" not in exported.text

    for role in ("member", "tenant_admin", "system_admin"):
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(_OPERATOR, _TENANT, _OPERATOR, role)
        for suffix in ("", "/actions", "/export"):
            assert (await client.get(path + suffix)).status_code == 403


@pytest.mark.asyncio
async def test_system_rotation_requires_a_durable_event(settings_app):
    from shared.db.models import SystemTenant
    from src.api import admin

    client, factory, app = settings_app
    app.include_router(admin.router, prefix="/api/v1")
    async with factory() as db:
        await db.run_sync(lambda session: SystemTenant.__table__.create(session.connection()))
        await db.commit()
    response = await client.post("/api/v1/admin/rotate-credentials")
    assert response.status_code == 200
    async with factory() as db:
        event = (await db.scalars(select(SystemAuditEvent))).one()
        assert (event.actor_email, event.action) == (_OPERATOR, "credentials.rotate")
        await db.execute(text(
            "ALTER TABLE system_audit_events ADD CONSTRAINT reject_rotation CHECK (false) NOT VALID"
        ))
        await db.commit()
    refused = await client.post("/api/v1/admin/rotate-credentials")
    assert refused.status_code == 500
