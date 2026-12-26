"""Model and project deletes report built legacy tables in existing audit events."""
from __future__ import annotations

import json
import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

import shared.physical_cleanup as cleanup
import shared.aggregate_table_ops as aggregate_ops
from shared.db.models import Project
from src.api import models, projects, versions
from src import kpi_cache


@pytest.mark.asyncio
@pytest.mark.parametrize("delete_kind", ["model", "project"])
@pytest.mark.parametrize("audit_fails", [False, True])
@pytest.mark.parametrize("repointed", [False, True])
async def test_delete_reports_unproven_aggregate_after_commit(
    monkeypatch, delete_kind, audit_fails, repointed,
):
    project_id, model_id, aggregate_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    named_id, query_id = uuid.uuid4(), uuid.uuid4()
    aggregate = types.SimpleNamespace(
        id=aggregate_id, status="fresh", built_for_storage_binding=None,
        physical_table_name="old_summary", target_schema="archive",
        physical_table_purged_at=None,
    )
    if repointed:
        recorded = {"target_id": "target", "project_connection_id": "connection", "routing_fingerprint": "old"}
        current = {**recorded, "routing_fingerprint": "new"}
        aggregate.built_for_storage_binding = recorded
        monkeypatch.setattr(
            aggregate_ops, "resolve_aggregate_physical_table", AsyncMock(
                side_effect=aggregate_ops.AggregateBuildLocationUnproven(
                    "connection repointed",
                    recorded_connection_identity=recorded,
                    current_connection_identity=current,
                )
            ),
        )
    transaction = [types.SimpleNamespace()]
    db = types.SimpleNamespace(
        info={"tenant_id": "acme"}, committed=False,
        sync_session=types.SimpleNamespace(get_transaction=lambda: transaction[0]),
    )

    async def commit():
        assert required_audit.await_count == 1
        db.committed = True
        transaction[0] = None

    async def tenant_db(_tenant):
        yield db

    monkeypatch.setattr("shared.named_query.refresh.resolve_named_query_physical_table", AsyncMock(return_value=None))

    async def cascade_delete(_db, _id):
        assert _db is db
        await cleanup.schedule_model_physical_cleanup(
            db, model_id=model_id, aggregate_definitions=[aggregate],
            named_query_artifacts=[types.SimpleNamespace(
                id=named_id, named_query_id=query_id, target_id=uuid.uuid4(),
                physical_table_name="saved_orders", target_schema="legacy",
                last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                row_manifest=None, source_update_previous_manifest=None,
            )],
            pocket_definitions=[], requested_by=f"{delete_kind}_delete",
        )
        return []

    cache = kpi_cache.KpiEvalCache()
    kpi_id = uuid.uuid4()
    cache.put("acme", model_id, kpi_id, 45)
    monkeypatch.setattr(kpi_cache, "get_kpi_cache", lambda: cache)
    eviction, refresh = AsyncMock(), AsyncMock()
    monkeypatch.setattr(versions, "_evict_query_router_cache", eviction)
    monkeypatch.setattr(versions, "_notify_agent_service_refresh_derived", refresh)
    db.commit = commit
    db.get = AsyncMock(side_effect=lambda entity, _id: (
        types.SimpleNamespace(display_name="Project") if entity is Project else None
    ))
    # The retained Named Query table has its own critical audit record.
    cleanup_audit = AsyncMock()
    monkeypatch.setattr("shared.audit.logger.audit_required", cleanup_audit)
    user = types.SimpleNamespace(tenant_id="acme", email="owner@example.test")
    endpoint = models if delete_kind == "model" else projects
    monkeypatch.setattr(endpoint, "get_tenant_db", tenant_db)
    # No other model refers to this one; the database test covers referring models.
    db.execute = AsyncMock(return_value=types.SimpleNamespace(
        scalars=lambda: types.SimpleNamespace(all=list),
    ))
    required_audit = AsyncMock(
        side_effect=RuntimeError("audit storage unavailable") if audit_fails else None
    )
    monkeypatch.setattr(endpoint, "audit_required", required_audit)
    if delete_kind == "model":
        monkeypatch.setattr(models, "ensure_model_in_project", AsyncMock(
            return_value=types.SimpleNamespace(display_name="Model"),
        ))
        monkeypatch.setattr(models, "delete_model_cascade", cascade_delete)
        monkeypatch.setattr(models, "emit_webhook", AsyncMock())
    else:
        monkeypatch.setattr(projects, "delete_project_cascade", cascade_delete)

    async def delete():
        if delete_kind == "model":
            return await models.delete_model(project_id, model_id, current_user=user)
        else:
            return await projects.delete_project(project_id, current_user=user, _=None)

    if audit_fails:
        with pytest.raises(RuntimeError, match="audit storage unavailable"):
            await delete()
        assert not db.committed
        assert cache.get("acme", model_id, kpi_id) == 45
        eviction.assert_not_awaited()
        refresh.assert_not_awaited()
    else:
        response = await delete()
        assert json.loads(response.body) == {
            "manual_cleanup": ["archive.old_summary", "legacy.saved_orders"], "cleanup_unconfirmed": [],
        }
        assert db.committed
        assert cache.get("acme", model_id, kpi_id) is None
        eviction.assert_awaited_once_with(model_id, "acme")
        if delete_kind == "model":
            refresh.assert_awaited_once_with("acme", [project_id])

    cleanup_audit.assert_awaited_once()
    assert cleanup_audit.await_args.kwargs["action"] == "named_query.manual_cleanup_required"
    assert cleanup_audit.await_args.kwargs["target_id"] == query_id
    record, = cleanup_audit.await_args.kwargs["detail"]["manual_cleanup_named_queries"]
    assert (record["target_schema"], record["physical_table_name"]) == ("legacy", "saved_orders")

    required_audit.assert_awaited_once()
    assert required_audit.await_args.kwargs["action"] == f"{delete_kind}.delete"
    expected_record = {
        "tenant": "acme", "model_id": str(model_id),
        "aggregate_id": str(aggregate_id), "target_schema": "archive",
        "physical_table_name": "old_summary",
    }
    if repointed:
        expected_record.update({
            "recorded_connection_identity": recorded,
            "current_connection_identity": current,
        })
    assert required_audit.await_args.kwargs["detail"] == {
        "manual_cleanup_aggregates": [expected_record],
        "manual_cleanup_named_queries": [{
            "model_id": str(model_id), "artifact_id": str(named_id),
            "target_schema": "legacy", "physical_table_name": "saved_orders",
        }],
    }
    assert cleanup.pop_scheduled_cleanup_task_ids(db) == []
    assert bool(cleanup.manual_cleanup_aggregates(db)) is audit_fails
