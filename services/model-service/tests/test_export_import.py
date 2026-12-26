"""
Unit tests for model export/import routes.
"""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from shared.tests.scoped_records import scoped_scalar

from .result_fakes import FakeScalarResult

from .conftest import TEST_MODEL_ID, TEST_PROJECT_ID, async_gen_from, client, make_mock_db, make_model

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class _ScalarResult:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return FakeScalarResult(self._items)

    def all(self):
        return self._items


def _measure_payload(measure_id: uuid.UUID, name: str) -> dict:
    return {
        "id": str(measure_id),
        "model_id": str(TEST_MODEL_ID),
        "name": name,
        "display_name": name,
        "source_column_id": None,
        "source_column_name": None,
        "source_table_id": None,
        "user_defined_attribute_id": None,
        "user_defined_attribute_name": None,
        "measure_type": "standard",
        "expression": None,
        "data_type": "numeric",
        "default_agg": "sum",
        "is_additive": True,
        "created_at": NOW.isoformat(),
        "updated_at": NOW.isoformat(),
    }


def _hierarchy_payload(
    *,
    hierarchy_id: uuid.UUID,
    key_attribute_id: uuid.UUID,
    level_attribute_id: uuid.UUID,
) -> dict:
    level_id = uuid.uuid4()
    return {
        "id": str(hierarchy_id),
        "model_id": str(TEST_MODEL_ID),
        "name": "Geo",
        "type": "explicit",
        "description": None,
        "segment_config": None,
        "date_config": None,
        "created_at": NOW.isoformat(),
        "updated_at": NOW.isoformat(),
        "levels": [
            {
                "id": str(level_id),
                "hierarchy_id": str(hierarchy_id),
                "name": "Region",
                "ordinal": 0,
                "key_attribute_id": str(key_attribute_id),
                "key_attribute_source": "physical_column",
                "description": None,
                "created_at": NOW.isoformat(),
                "updated_at": NOW.isoformat(),
                "attributes": [
                    {
                        "id": str(uuid.uuid4()),
                        "attribute_id": str(level_attribute_id),
                        "attribute_source": "physical_column",
                        "role": "display",
                    }
                ],
            }
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["display", "filter", "comparison"])
async def test_import_model_keeps_hierarchy_attribute_roles_and_reports_skipped_measures(client, role):
    mock_db = _db_with_integer_key_column()

    body = {
        "replace_hierarchies": False,
        "measures": [_measure_payload(uuid.uuid4(), "total_revenue")],
        "hierarchies": [
            _hierarchy_payload(
                hierarchy_id=uuid.uuid4(),
                key_attribute_id=uuid.uuid4(),
                level_attribute_id=uuid.uuid4(),
            )
        ],
    }

    body["hierarchies"][0]["levels"][0]["attributes"][0]["role"] = role
    with (
        patch("src.api.export.get_tenant_db", async_gen_from(mock_db)),
    ):
        resp = await client.post(f"{PREFIX}/import", json=body)

    assert resp.status_code == 200
    data = resp.json()
    assert data["imported_hierarchies"] == 1
    assert data["imported_levels"] == 1
    warning, = data["warnings"]
    assert "total_revenue" in warning and "skipped" in warning
    assert mock_db.commit.await_count == 1
    assert mock_db.rollback.await_count == 0
    attributes = [call.args[0] for call in mock_db.add.call_args_list
                  if type(call.args[0]).__name__ == "HierarchyLevelAttribute"]
    assert [attribute.role for attribute in attributes] == [role]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["key", "level"])
async def test_import_model_hierarchies_rolls_back_on_invalid_level_attribute(client, missing):
    mock_db = _db_with_integer_key_column()

    body = {
        "replace_hierarchies": False,
        "measures": [],
        "hierarchies": [
            _hierarchy_payload(
                hierarchy_id=uuid.uuid4(),
                key_attribute_id=uuid.uuid4(),
                level_attribute_id=uuid.uuid4(),
            )
        ],
    }

    level = body["hierarchies"][0]["levels"][0]
    missing_id = uuid.UUID(level["key_attribute_id"] if missing == "key" else level["attributes"][0]["attribute_id"])
    real_get = mock_db.get.side_effect

    async def get(entity, identity):
        if entity.__name__ == "ModelColumn" and identity == missing_id:
            return None
        return await real_get(entity, identity)

    mock_db.get.side_effect = get
    with patch("src.api.export.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.post(f"{PREFIX}/import", json=body)

    assert resp.status_code == 422
    assert f"{missing} attribute that does not exist" in resp.json()["detail"]
    mock_db.add.assert_not_called()
    assert mock_db.commit.await_count == 0
    assert mock_db.rollback.await_count == 1


def _encoded_hierarchy_body(*, date_config, key_encoding="year_month_integer") -> dict:
    hierarchy = _hierarchy_payload(
        hierarchy_id=uuid.uuid4(), key_attribute_id=uuid.uuid4(), level_attribute_id=uuid.uuid4(),
    )
    hierarchy.update(name="Calendar", dimension_kind="time", date_config=date_config)
    hierarchy["levels"][0].update(name="Month", time_unit="month", key_encoding=key_encoding)
    return {"replace_hierarchies": False, "measures": [], "hierarchies": [hierarchy]}


def _db_with_integer_key_column(period_date_id=None):
    model = make_model()
    mock_db = make_mock_db()

    table_id = uuid.uuid4()

    async def _get(entity, _id):
        if entity.__name__ == "ModelColumn":
            return types.SimpleNamespace(id=_id, data_type="DATE" if _id == period_date_id else "INTEGER", column_name="period",
                                         model_table_id=table_id)
        if entity.__name__ == "ModelTable":
            return types.SimpleNamespace(id=table_id, model_id=TEST_MODEL_ID,
                                         alias="calendar", display_name="Calendar", physical_name="calendar")
        return model

    mock_db.get = AsyncMock(side_effect=_get)
    # The only scalar that is not a row is the source's connector type.
    mock_db.scalar = AsyncMock(side_effect=scoped_scalar(mock_db, default="postgresql"))
    mock_db.execute = AsyncMock(return_value=_ScalarResult([]))
    return mock_db


@pytest.mark.asyncio
async def test_import_keeps_a_compatible_level_key_encoding(client):
    """Bug-10719: the declaration travels with the exported hierarchy."""
    period_date_id = uuid.uuid4()
    mock_db = _db_with_integer_key_column(period_date_id)
    body = _encoded_hierarchy_body(
        date_config={"source_attribute_id": str(period_date_id), "source_attribute_source": "physical_column"},
    )
    with (
        patch("src.api.export.get_tenant_db", async_gen_from(mock_db)),
    ):
        resp = await client.post(f"{PREFIX}/import", json=body)

    assert resp.status_code == 200, resp.text
    levels = [c.args[0] for c in mock_db.add.call_args_list if type(c.args[0]).__name__ == "HierarchyLevel"]
    assert [lv.key_encoding for lv in levels] == ["year_month_integer"]


@pytest.mark.asyncio
async def test_import_refuses_a_level_key_encoding_without_a_declared_date(client):
    mock_db = _db_with_integer_key_column()
    body = _encoded_hierarchy_body(date_config=None)
    with (
        patch("src.api.export.get_tenant_db", async_gen_from(mock_db)),
    ):
        resp = await client.post(f"{PREFIX}/import", json=body)

    assert resp.status_code == 422
    assert "Calendar" in resp.json()["detail"] and "Month" in resp.json()["detail"]
    assert mock_db.commit.await_count == 0
    assert mock_db.rollback.await_count == 1
