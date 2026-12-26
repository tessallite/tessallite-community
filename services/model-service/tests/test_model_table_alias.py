"""Explicit ModelTable alias behaviour at the model-service boundary."""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from shared.db.models import DataSource, Dimension, Measure, Model, ModelColumn, ModelTable
from shared.schemas.pydantic_models import ModelTableCreate
from shared.semantic.model_table_alias import (
    ModelTableAliasError,
    validate_alias_columns,
    validate_alias_identity,
)
from src.api.tables import create_table

from .conftest import make_mock_db
from .result_fakes import FakeResult


pytestmark = pytest.mark.unit

PROJECT_ID = uuid.uuid4()
MODEL_ID = uuid.uuid4()
SOURCE_ID = uuid.uuid4()
CANONICAL_ID = uuid.uuid4()
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _canonical(*, alias_of_table_id=None, source_id=SOURCE_ID):
    return types.SimpleNamespace(
        id=CANONICAL_ID,
        model_id=MODEL_ID,
        source_id=source_id,
        alias_of_table_id=alias_of_table_id,
        table_type="fact",
        physical_name="public.orders",
        alias="orders",
        display_name="Orders",
    )


def _column(name: str, data_type: str, *, table_id=CANONICAL_ID):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_table_id=table_id,
        column_name=name,
        display_name=name.title(),
        description=None,
        is_hidden=False,
        hidden_reason=None,
        is_primary_key=name == "order_id",
        data_type=data_type,
        is_nullable=True,
        cardinality_estimate=None,
        drift_removed=False,
        source_collation=None,
    )


def _alias_db(canonical, canonical_columns):
    db = make_mock_db()
    model = types.SimpleNamespace(id=MODEL_ID, project_id=PROJECT_ID)
    source = types.SimpleNamespace(id=SOURCE_ID, model_id=MODEL_ID)
    db.get = AsyncMock(
        side_effect=lambda entity, _entity_id: (
            model if entity is Model else source if entity is DataSource else None
        )
    )

    async def _execute(statement, *_args, **_kwargs):
        text = str(statement)
        if "FROM data_sources" in text:
            return FakeResult([source])
        if "FROM model_columns" in text:
            return FakeResult(canonical_columns)
        if "FROM model_tables" in text and "count(*)" not in text.lower():
            return FakeResult([canonical])
        if "count" in text.lower():
            return FakeResult([(0,)])
        return FakeResult([])

    db.execute = AsyncMock(side_effect=_execute)
    return db


def _capture_table_and_columns(db):
    added = []

    def _add(obj):
        added.append(obj)
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = NOW
        if getattr(obj, "updated_at", None) is None:
            obj.updated_at = NOW
        if isinstance(obj, ModelTable):
            obj.row_count_estimate = None
            obj.last_stats_at = None

    db.add = MagicMock(side_effect=_add)
    return added


def test_alias_relationship_is_direct_and_identity_is_canonical_only():
    canonical = _canonical()
    alias = types.SimpleNamespace(
        model_id=MODEL_ID,
        source_id=SOURCE_ID,
        physical_name=canonical.physical_name,
        table_type="fact",
        alias_of_table_id=canonical.id,
    )
    validate_alias_identity(alias, canonical)

    with pytest.raises(ModelTableAliasError, match="canonical ModelTable"):
        validate_alias_identity(alias, _canonical(alias_of_table_id=uuid.uuid4()))

    with pytest.raises(ModelTableAliasError, match="supplied canonical"):
        validate_alias_identity(
            {**alias.__dict__, "alias_of_table_id": uuid.uuid4()}, canonical
        )


def test_alias_columns_require_source_ids_and_compatible_types():
    canonical = [_column("order_id", "INTEGER"), _column("amount", "NUMERIC")]
    def copied(source, data_type=None):
        return types.SimpleNamespace(
            **{**vars(source), "id": uuid.uuid4(), "alias_of_column_id": source.id,
               "data_type": data_type or source.data_type},
        )
    validate_alias_columns(canonical, [copied(canonical[1], "DECIMAL"), copied(canonical[0], "BIGINT")])
    with pytest.raises(ModelTableAliasError, match="missing canonical"):
        validate_alias_columns(canonical, [copied(canonical[0])])
    with pytest.raises(ModelTableAliasError, match="incompatible type"):
        validate_alias_columns(canonical, [copied(canonical[0]), copied(canonical[1], "DATE")])
    with pytest.raises(ModelTableAliasError, match="no source column id"):
        validate_alias_columns(canonical, [_column("order_id", "INTEGER"), _column("amount", "NUMERIC")])


@pytest.mark.asyncio
async def test_create_alias_reuses_canonical_physical_identity_and_clones_only_columns():
    canonical = _canonical()
    canonical_columns = [_column("order_id", "INTEGER"), _column("amount", "NUMERIC")]
    db = _alias_db(canonical, canonical_columns)
    added = _capture_table_and_columns(db)

    with (
        patch("src.api.tables.get_tenant_db", _tenant_db(db)),
        patch("src.api.tables.acquire_model_definition_lock", new=AsyncMock()),
    ):
        response = await create_table(
            PROJECT_ID,
            MODEL_ID,
            SOURCE_ID,
            ModelTableCreate(
                table_type="fact",
                physical_name=canonical.physical_name,
                alias_of_table_id=canonical.id,
                alias="orders_shipments",
                display_name="Orders shipments",
            ),
            current_user=types.SimpleNamespace(tenant_id="tenant"),
        )

    alias = next(item for item in added if isinstance(item, ModelTable))
    alias_columns = [item for item in added if isinstance(item, ModelColumn)]
    assert {c.alias_of_column_id for c in alias_columns} == {c.id for c in canonical_columns}
    assert response.alias_of_table_id == canonical.id
    assert alias.alias_of_table_id == canonical.id
    assert alias.physical_name == canonical.physical_name
    assert [(item.column_name, item.data_type) for item in alias_columns] == [
        ("order_id", "INTEGER"),
        ("amount", "NUMERIC"),
    ]
    assert not any(isinstance(item, (Measure, Dimension)) for item in added)


@pytest.mark.asyncio
async def test_create_alias_rejects_conflicting_physical_identity_before_write():
    canonical = _canonical()
    db = _alias_db(canonical, [_column("order_id", "INTEGER")])
    added = _capture_table_and_columns(db)

    with (
        patch("src.api.tables.get_tenant_db", _tenant_db(db)),
        patch("src.api.tables.acquire_model_definition_lock", new=AsyncMock()),
    ):
        with pytest.raises(HTTPException) as exc:
            await create_table(
                PROJECT_ID,
                MODEL_ID,
                SOURCE_ID,
                ModelTableCreate(
                    table_type="fact",
                    physical_name="public.other_orders",
                    alias_of_table_id=canonical.id,
                    alias="other_orders",
                    display_name="Other orders",
                ),
                current_user=types.SimpleNamespace(tenant_id="tenant"),
            )

    assert exc.value.status_code == 422
    assert "physical_name" in exc.value.detail
    assert not any(isinstance(item, ModelTable) for item in added)


@pytest.mark.asyncio
async def test_create_alias_rejects_alias_chain_target():
    canonical = _canonical(alias_of_table_id=uuid.uuid4())
    db = _alias_db(canonical, [])
    added = _capture_table_and_columns(db)

    with (
        patch("src.api.tables.get_tenant_db", _tenant_db(db)),
        patch("src.api.tables.acquire_model_definition_lock", new=AsyncMock()),
    ):
        with pytest.raises(HTTPException) as exc:
            await create_table(
                PROJECT_ID,
                MODEL_ID,
                SOURCE_ID,
                ModelTableCreate(
                    table_type="fact",
                    physical_name=canonical.physical_name,
                    alias_of_table_id=canonical.id,
                    alias="chain",
                    display_name="Chain",
                ),
                current_user=types.SimpleNamespace(tenant_id="tenant"),
            )

    assert exc.value.status_code == 400
    assert "directly" in exc.value.detail
    assert not added


def _tenant_db(db):
    async def _gen(_tenant_id):
        yield db

    return _gen


@pytest.mark.asyncio
async def test_calendar_alias_keeps_its_scoped_registration_and_canonical_columns():
    """Bug-11103: generated and bound registrations use the ordinary alias owner."""
    canonical = _canonical()
    canonical.table_type = "calendar"
    canonical.calendar_table_id = uuid.uuid4()
    canonical.physical_name = "public.dates"
    columns = [_column("date_key", "DATE"), _column("year_no", "INTEGER")]
    db = _alias_db(canonical, columns)
    added = _capture_table_and_columns(db)
    calendar = types.SimpleNamespace(id=canonical.calendar_table_id, data_source_id=SOURCE_ID)
    with (
        patch("src.api.tables.get_tenant_db", _tenant_db(db)),
        patch("src.api.tables.acquire_model_definition_lock", new=AsyncMock()),
        patch("src.api.tables.ensure_calendar_table_in_model", new=AsyncMock(return_value=calendar)) as scope,
    ):
        response = await create_table(
            PROJECT_ID, MODEL_ID, SOURCE_ID,
            ModelTableCreate(table_type="calendar", physical_name=canonical.physical_name,
                alias_of_table_id=canonical.id, alias="delivery_dates", display_name="Delivery dates"),
            current_user=types.SimpleNamespace(tenant_id="tenant"),
        )
    scope.assert_awaited_once_with(db, project_id=PROJECT_ID, model_id=MODEL_ID,
        calendar_table_id=calendar.id, required=True)
    assert response.calendar_table_id == calendar.id
    assert response.alias_of_table_id == canonical.id
    assert [c.column_name for c in added if isinstance(c, ModelColumn)] == ["date_key", "year_no"]
    assert not any(isinstance(item, (Measure, Dimension)) for item in added)


def test_calendar_registration_stays_with_the_calendar_setup_owner():
    from pydantic import ValidationError
    with pytest.raises(ValidationError, match="Register a calendar"):
        ModelTableCreate(table_type="calendar", physical_name="public.dates", display_name="Dates")
