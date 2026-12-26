"""Bug-10222: apply-classification performs the same complete table-type
transition as the ordinary table update: unbinding a table that leaves
``calendar`` and revalidating the model (a new fact anchor changes which
objects are reachable). A no-op classification does neither. Both endpoints
accept only fact / dim_aggregate / dim_detail as the new type."""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from starlette.requests import Request

from src.api.tables import ApplyClassificationRequest, apply_classification, update_table
from shared.schemas.pydantic_models import ModelTableUpdate
from tests.test_table_project_scope_binding import (
    CALLER_PROJECT,
    MODEL_ID,
    SOURCE_ID,
    TABLE_ID,
    TENANT,
    _db,
    _patch,
)

pytestmark = pytest.mark.unit


async def _classify(db, table_type):
    tenant_patch, lock_patch = _patch(db)
    register = AsyncMock()
    revalidate = AsyncMock()
    # The 2.0 alias-dependents guard is covered by its own tests; the mocked
    # session cannot answer its existence query, so it is neutral here.
    with tenant_patch, lock_patch, \
            patch("src.api.tables._assert_no_alias_dependents", AsyncMock()), \
            patch("src.api.calendar.auto_register_calendar_from_classification", register), \
            patch("shared.semantic.model_validator.revalidate_model", revalidate):
        await apply_classification(
            CALLER_PROJECT, MODEL_ID, SOURCE_ID, TABLE_ID,
            ApplyClassificationRequest(table_type=table_type, overrides=[]),
            request=Request({"type": "http", "headers": []}),
            current_user=TENANT,
        )
    return register, revalidate


@pytest.mark.asyncio
async def test_classifying_as_the_fact_anchor_revalidates_the_model():
    db = _db(model_project_id=CALLER_PROJECT, classified=True)
    register, revalidate = await _classify(db, "fact")
    assert db._table.table_type == "fact"
    register.assert_not_awaited()
    revalidate.assert_awaited_once_with(MODEL_ID, db, aggregates=False)


@pytest.mark.asyncio
async def test_classifying_away_from_calendar_unbinds_it_and_revalidates():
    db = _db(model_project_id=CALLER_PROJECT, classified=True)
    db._table.table_type = "calendar"
    db._table.calendar_table_id = uuid.uuid4()
    register, revalidate = await _classify(db, "fact")
    assert db._table.calendar_table_id is None
    register.assert_not_awaited()
    revalidate.assert_awaited_once_with(MODEL_ID, db, aggregates=False)


@pytest.mark.asyncio
async def test_noop_classification_neither_registers_nor_revalidates():
    db = _db(model_project_id=CALLER_PROJECT, classified=True)
    register, revalidate = await _classify(db, "dim_detail")
    register.assert_not_awaited()
    revalidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_table_takes_the_same_transition():
    db = _db(model_project_id=CALLER_PROJECT)
    tenant_patch, lock_patch = _patch(db)
    register, revalidate = AsyncMock(), AsyncMock()
    with tenant_patch, lock_patch, \
            patch("src.api.tables._assert_no_alias_dependents", AsyncMock()), \
            patch("src.api.calendar.auto_register_calendar_from_classification", register), \
            patch("shared.semantic.model_validator.revalidate_model", revalidate), \
            patch("src.api.tables.ModelTableResponse.model_validate", lambda t: t):
        await update_table(
            CALLER_PROJECT, MODEL_ID, SOURCE_ID, TABLE_ID,
            ModelTableUpdate(table_type="fact"), current_user=TENANT,
        )
    register.assert_not_awaited()
    revalidate.assert_awaited_once_with(MODEL_ID, db, aggregates=False)
