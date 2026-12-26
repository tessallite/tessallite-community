"""Bug-8786: refresh routes must bind project -> model -> aggregate.

Test escape: every handler in ``src/api/refresh.py`` declared ``project_id`` and
``model_id`` as path parameters and then queried by ``agg_id`` alone. RBAC
(``require_role``) reads ``project_id`` from the path and checks the CALLER'S
binding for that project; it never proves the nested resource belongs to it. So
a caller with a legitimate binding in project A could pass project_id=A to
satisfy RBAC and a model/aggregate from project B, and read or mutate B.
Nothing asserted that a nested route rejects a foreign resource.

Guard: these tests. Tier: T1.
"""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from shared.db.models import AggregateDefinition, Model
from shared.tests.scoped_records import scoped_scalar
from shared.schemas.pydantic_models import RefreshPolicyCreate
from src.api.refresh import (
    get_incremental_options,
    get_refresh_policy,
    list_model_refresh_runs,
    list_refresh_runs,
    upsert_refresh_policy,
)

TENANT = types.SimpleNamespace(tenant_id="acme")


def _db(*, model_project_id, agg_model_id):
    """A db whose Model/AggregateDefinition belong to the given owners."""
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    result.scalars.return_value.all.return_value = []
    result.all.return_value = []
    db.execute = AsyncMock(return_value=result)
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    async def _get(entity, entity_id):
        if entity is Model:
            return types.SimpleNamespace(id=entity_id, project_id=model_project_id)
        if entity is AggregateDefinition:
            return types.SimpleNamespace(
                id=entity_id, model_id=agg_model_id, physical_table_name="agg_t"
            )
        return None

    db.get = AsyncMock(side_effect=_get)
    db.scalar = AsyncMock(side_effect=scoped_scalar(db))
    return db


def _patch(db):
    async def _tenant_db(_tenant_id):
        yield db

    return patch("src.api.refresh.get_tenant_db", new=_tenant_db)


BODY = RefreshPolicyCreate(
    refresh_mode="incremental",
    cron_expression="0 2 * * *",
    incremental_column="business_date",
    incremental_append_only=True,
)


@pytest.mark.asyncio
async def test_upsert_policy_rejects_model_from_another_project():
    """The write path is the one that matters most: no cross-project mutation."""
    caller_project, other_project = uuid.uuid4(), uuid.uuid4()
    model_id = uuid.uuid4()
    db = _db(model_project_id=other_project, agg_model_id=model_id)

    with _patch(db), pytest.raises(HTTPException) as exc:
        await upsert_refresh_policy(
            caller_project, model_id, uuid.uuid4(), BODY, current_user=TENANT
        )
    assert exc.value.status_code == 404
    assert exc.value.detail in {"Model not found", "Aggregate not found"}
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_upsert_policy_rejects_aggregate_from_another_model():
    caller_project = uuid.uuid4()
    db = _db(model_project_id=caller_project, agg_model_id=uuid.uuid4())

    with _patch(db), pytest.raises(HTTPException) as exc:
        await upsert_refresh_policy(
            caller_project, uuid.uuid4(), uuid.uuid4(), BODY, current_user=TENANT
        )
    assert exc.value.status_code == 404
    assert exc.value.detail in {"Model not found", "Aggregate not found"}
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [get_refresh_policy, get_incremental_options])
async def test_refresh_settings_reject_aggregate_from_another_model(read):
    caller_project = uuid.uuid4()
    db = _db(model_project_id=caller_project, agg_model_id=uuid.uuid4())

    with _patch(db), pytest.raises(HTTPException) as exc:
        await read(
            caller_project, uuid.uuid4(), uuid.uuid4(), current_user=TENANT
        )
    assert exc.value.status_code == 404
    assert exc.value.detail in {"Model not found", "Aggregate not found"}


@pytest.mark.asyncio
async def test_run_history_rejects_aggregate_from_another_model():
    caller_project = uuid.uuid4()
    db = _db(model_project_id=caller_project, agg_model_id=uuid.uuid4())

    with _patch(db), pytest.raises(HTTPException) as exc:
        await list_refresh_runs(
            caller_project, uuid.uuid4(), uuid.uuid4(), current_user=TENANT
        )
    assert exc.value.status_code == 404
    assert exc.value.detail in {"Model not found", "Aggregate not found"}


@pytest.mark.asyncio
async def test_model_run_history_rejects_model_from_another_project():
    """The model-level route filtered by model_id but never proved the project."""
    caller_project = uuid.uuid4()
    db = _db(model_project_id=uuid.uuid4(), agg_model_id=uuid.uuid4())

    with _patch(db), pytest.raises(HTTPException) as exc:
        await list_model_refresh_runs(caller_project, uuid.uuid4(), current_user=TENANT)
    assert exc.value.status_code == 404
    assert exc.value.detail == "Model not found"


@pytest.mark.asyncio
async def test_correctly_scoped_request_is_allowed():
    """The guard must not be a blanket denial — a valid chain still works."""
    project_id, model_id = uuid.uuid4(), uuid.uuid4()
    db = _db(model_project_id=project_id, agg_model_id=model_id)

    with _patch(db):
        runs = await list_refresh_runs(
            project_id, model_id, uuid.uuid4(), current_user=TENANT
        )
    assert runs == []


@pytest.mark.asyncio
async def test_refresh_history_shows_a_recovery_action_for_an_old_drift_failure():
    """Bug-14239. Refresh history describes how to recover older failures."""
    project_id, model_id, aggregate_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    db = _db(model_project_id=project_id, agg_model_id=model_id)
    now = datetime.now(timezone.utc)
    detail = "source_column_id changed"
    run = types.SimpleNamespace(
        id=uuid.uuid4(), aggregate_definition_id=aggregate_id, refresh_mode="full",
        status="failed", started_at=now, completed_at=now, rows_written=None,
        bytes_processed=None, triggered_by="manual",
        error_message=f"Bug-7901 fail-closed: live model definitions have drifted. Drift: {detail}",
    )
    db.execute.return_value.scalars.return_value.all.return_value = [run]

    with _patch(db):
        (response,) = await list_refresh_runs(project_id, model_id, aggregate_id, current_user=TENANT)

    assert response.status == "failed"
    assert "Deploy the model" in response.error_message
    assert detail not in response.error_message
    assert detail in run.error_message


@pytest.mark.asyncio
async def test_aggregate_history_orders_equal_timestamps_by_id():
    project_id, model_id = uuid.uuid4(), uuid.uuid4()
    db = _db(model_project_id=project_id, agg_model_id=model_id)
    with _patch(db):
        await list_refresh_runs(project_id, model_id, uuid.uuid4(), current_user=TENANT)
    statements = [str(call.args[0]) for call in db.execute.call_args_list]
    history = next(sql for sql in statements if "ORDER BY" in sql)
    assert "aggregate_refresh_runs.started_at DESC, aggregate_refresh_runs.id DESC" in history
