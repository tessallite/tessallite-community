"""Verify measure create persists all accepted semantic fields.

The create endpoint previously dropped description, display_folder,
semi_additive_behavior, semi_additive_account_column_id, hierarchy_id,
and date_dimension_column_id. This test ensures they are persisted.
"""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from shared.db.models import HierarchyDefinition, Measure
from .conftest import (
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    client,
    make_mock_db,
    routed_execute,
)

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/measures"


def _patch_scope():
    async def _noop(db, *, project_id, model_id):
        return None
    return patch("src.api.measures.ensure_model_in_project", _noop)


def _col_row(col_id, table_id):
    return types.SimpleNamespace(
        id=col_id,
        column_name="amount",
        model_table_id=table_id,
        data_type="numeric",
        alias_of_column_id=None,
    )


def _make_db_for_create(col_id, table_id, *, hierarchy_id=None, date_dim_col_id=None):
    mock_db = make_mock_db()
    col = _col_row(col_id, table_id)
    table = types.SimpleNamespace(
        id=table_id, model_id=TEST_MODEL_ID, alias_of_table_id=None, table_type="fact",
    )

    model_col = types.SimpleNamespace(
        id=col_id,
        column_name="amount",
        model_table_id=table_id,
        is_hidden=False,
    )

    hierarchy_obj = None
    if hierarchy_id is not None:
        hierarchy_obj = types.SimpleNamespace(
            id=hierarchy_id,
            model_id=TEST_MODEL_ID,
            name="Time Hierarchy",
            dimension_kind="time",
        )

    date_dim_col_obj = None
    fact_table_obj = None
    if date_dim_col_id is not None:
        date_dim_col_obj = types.SimpleNamespace(
            id=date_dim_col_id,
            column_name="order_date",
            model_table_id=table_id,
        )
        fact_table_obj = types.SimpleNamespace(
            id=table_id,
            model_id=TEST_MODEL_ID,
            table_type="fact",
        )

    # Bug-11946: scoped lookups return ordinary rows, including alias metadata.
    mock_db.execute = AsyncMock(side_effect=routed_execute(
        model_columns=[col], model_tables=[table],
        hierarchy_definitions=[hierarchy_obj] if hierarchy_obj else [],
    ))

    async def _get(cls, key):
        if key == col_id:
            return model_col
        if hierarchy_obj and key == hierarchy_id:
            return hierarchy_obj
        if date_dim_col_obj and key == date_dim_col_id:
            return date_dim_col_obj
        if fact_table_obj and key == table_id:
            return fact_table_obj
        return None

    mock_db.get = AsyncMock(side_effect=_get)

    async def _refresh(obj):
        obj.id = obj.id or uuid.uuid4()
        obj.created_at = obj.created_at or NOW
        obj.updated_at = obj.updated_at or NOW
        obj.is_hidden = getattr(obj, "is_hidden", False)
        obj.is_invalid = getattr(obj, "is_invalid", False)
        obj.invalid_reason = getattr(obj, "invalid_reason", None)

    mock_db.refresh = AsyncMock(side_effect=_refresh)
    return mock_db


@pytest.mark.asyncio
async def test_create_refuses_per_row_use_of_a_completed_value(client):
    db = _make_db_for_create(uuid.uuid4(), uuid.uuid4())
    completed = Measure(id=uuid.uuid4(), name="Margin", measure_type="calculated",
                        calc_agg_mode="expression_as_written", expression='measure("Revenue") * 2')
    db.execute = AsyncMock(side_effect=routed_execute(selected_rows={Measure: [completed]}))
    with (
        _patch_scope(),
        patch("src.api.measures.get_tenant_db", async_gen_from(db)),
        patch("src.api.measures.assert_attribute_names_available", AsyncMock()),
    ):
        resp = await client.post(PREFIX, json={
            "name": "Outer", "measure_type": "calculated", "expression": 'measure("Margin") * 2',
            "calc_agg_mode": "per_row_then_aggregate",
        })
    assert resp.status_code == 400
    assert "expression_as_written" in resp.json()["detail"]
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_persists_description_and_display_folder(client):
    col_id = uuid.uuid4()
    table_id = uuid.uuid4()
    mock_db = _make_db_for_create(col_id, table_id)

    with (
        _patch_scope(),
        patch("src.api.measures.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.measures._glossary_text_for_target", AsyncMock(return_value=None)),
    ):
        resp = await client.post(PREFIX, json={
            "name": "test_revenue",
            "source_table_id": str(table_id),
            "source_column_name": "amount",
            "measure_type": "standard",
            "description": "Total revenue across all channels",
            "display_folder": "Finance/Revenue",
        })

    assert resp.status_code == 201, resp.text
    added_objects = [call[0][0] for call in mock_db.add.call_args_list]
    measure = next(o for o in added_objects if isinstance(o, Measure))
    assert measure.description == "Total revenue across all channels"
    assert measure.display_folder == "Finance/Revenue"


@pytest.mark.asyncio
async def test_create_persists_semi_additive_behavior(client):
    col_id = uuid.uuid4()
    table_id = uuid.uuid4()
    # Bug-10929: a semi-additive behaviour is saved together with the measure's
    # default date dimension. Which dimensions qualify is proven against real
    # Postgres in tests/integration/test_default_date_dimension_db.py; this
    # mock-session test only checks that the fields reach the row.
    date_dim_col_id = uuid.uuid4()
    mock_db = _make_db_for_create(col_id, table_id, date_dim_col_id=date_dim_col_id)

    with (
        _patch_scope(),
        patch("src.api.measures.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.measures._glossary_text_for_target", AsyncMock(return_value=None)),
        patch("src.api.measures.validate_default_date", AsyncMock(return_value=None)),
    ):
        resp = await client.post(PREFIX, json={
            "name": "balance",
            "source_table_id": str(table_id),
            "source_column_name": "amount",
            "measure_type": "standard",
            "semi_additive_behavior": "last_non_empty",
            "date_dimension_column_id": str(date_dim_col_id),
        })

    assert resp.status_code == 201, resp.text
    added_objects = [call[0][0] for call in mock_db.add.call_args_list]
    measure = next(o for o in added_objects if isinstance(o, Measure))
    assert measure.semi_additive_behavior == "last_non_empty"
    assert measure.date_dimension_column_id == date_dim_col_id


@pytest.mark.asyncio
async def test_create_persists_hierarchy_and_date_dimension(client):
    col_id = uuid.uuid4()
    table_id = uuid.uuid4()
    hierarchy_id = uuid.uuid4()
    date_dim_col_id = uuid.uuid4()
    mock_db = _make_db_for_create(col_id, table_id, hierarchy_id=hierarchy_id, date_dim_col_id=date_dim_col_id)

    with (
        _patch_scope(),
        patch("src.api.measures.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.measures._glossary_text_for_target", AsyncMock(return_value=None)),
        # Eligibility of the chosen date is proven against real Postgres in
        # tests/integration/test_default_date_dimension_db.py (Bug-10929).
        patch("src.api.measures.validate_default_date", AsyncMock(return_value=None)),
    ):
        resp = await client.post(PREFIX, json={
            "name": "revenue",
            "source_table_id": str(table_id),
            "source_column_name": "amount",
            "measure_type": "standard",
            "hierarchy_id": str(hierarchy_id),
            "date_dimension_column_id": str(date_dim_col_id),
        })

    assert resp.status_code == 201, resp.text
    added_objects = [call[0][0] for call in mock_db.add.call_args_list]
    measure = next(o for o in added_objects if isinstance(o, Measure))
    assert str(measure.hierarchy_id) == str(hierarchy_id)
    assert str(measure.date_dimension_column_id) == str(date_dim_col_id)

@pytest.mark.asyncio
async def test_create_persists_measure_level_hidden_flag(client):
    """A measure can be hidden without hiding its source column."""
    col_id = uuid.uuid4()
    table_id = uuid.uuid4()
    mock_db = _make_db_for_create(col_id, table_id)

    with (
        _patch_scope(),
        patch("src.api.measures.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.measures._glossary_text_for_target", AsyncMock(return_value=None)),
    ):
        resp = await client.post(PREFIX, json={
            "name": "hidden_amount",
            "source_table_id": str(table_id),
            "source_column_name": "amount",
            "measure_type": "standard",
            "is_hidden": True,
        })

    assert resp.status_code == 201, resp.text
    added_objects = [call[0][0] for call in mock_db.add.call_args_list]
    measure = next(o for o in added_objects if isinstance(o, Measure))
    assert measure.is_hidden is True
