"""Declared period-key encoding on hierarchy levels (Bug-10719).

A declaration is accepted only when it fits the level's unit, its key type and
the hierarchy's declared Gregorian date; a change to any of those withdraws it.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from .conftest import (
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    client,
    make_mock_db,
    make_model,
)

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}"
_DATED = {"source_attribute_id": str(uuid.uuid4()), "source_attribute_source": "physical_column"}


def _hierarchy(**overrides) -> types.SimpleNamespace:
    values = dict(
        id=uuid.uuid4(), model_id=TEST_MODEL_ID, name="Calendar", type="explicit",
        dimension_kind="time", description=None, segment_config=None,
        date_config=dict(_DATED), calendar_type="standard", fiscal_year_start_month=None,
        is_default_time=False,
    )
    values.update(overrides)
    return types.SimpleNamespace(**values)


def _key(data_type: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(ref=types.SimpleNamespace(data_type=data_type, name="period"),
                                 table=types.SimpleNamespace(id=uuid.uuid4()))


def _level(**overrides) -> types.SimpleNamespace:
    values = dict(
        id=uuid.uuid4(), name="Month", ordinal=1, key_attribute_id=uuid.uuid4(),
        key_attribute_source="physical_column", description=None, time_unit="month",
        allowed_time_calcs=[], key_encoding="year_month_integer",
    )
    values.update(overrides)
    return types.SimpleNamespace(**values)


def _patches(mock_db, hierarchy, *, key_type="INTEGER", level=None):
    stack = [
        patch("src.api.hierarchies.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.hierarchies.ensure_model_in_project", new=AsyncMock(return_value=make_model())),
        patch("src.api.hierarchies._load_hierarchy_or_404", new=AsyncMock(return_value=hierarchy)),
        patch("src.api.hierarchies._levels_for_hierarchy", new=AsyncMock(return_value=[])),
        patch("src.api.hierarchies._resolve_attribute", new=AsyncMock(return_value=_key(key_type))),
        patch("src.api.hierarchies._reindex_levels", new=AsyncMock()),
        patch("src.api.hierarchies._validate_hierarchy_levels", new=AsyncMock()),
        patch("src.api.hierarchies._level_response", new=AsyncMock(return_value={
            "id": str(uuid.uuid4()), "hierarchy_id": str(hierarchy.id), "name": "Month",
            "ordinal": 0, "attributes": [],
            "key_attribute": {
                "id": str(uuid.uuid4()), "name": "period", "table_id": str(uuid.uuid4()),
                "table_name": "calendar", "data_type": "INTEGER", "source": "physical_column",
            },
        })),
        patch("src.api.hierarchies._hierarchy_detail", new=AsyncMock(return_value={
            "id": str(hierarchy.id), "model_id": str(TEST_MODEL_ID), "name": "Calendar",
            "type": "explicit", "levels": [], "description": None, "segment_config": None,
            "date_config": None, "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        })),
    ]
    if level is not None:
        stack.append(patch("src.api.hierarchies._load_level_or_404", new=AsyncMock(return_value=level)))
    return stack


class _Enter:
    def __init__(self, patches):
        self._patches = patches

    def __enter__(self):
        for p in self._patches:
            p.start()

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False


def _create_body(encoding, *, time_unit="month"):
    return {
        "name": "Month", "ordinal": 0, "key_attribute_id": str(uuid.uuid4()),
        "key_attribute_source": "physical_column", "time_unit": time_unit,
        "key_encoding": encoding,
    }


def _added_level(mock_db):
    return next(
        call.args[0] for call in mock_db.add.call_args_list
        if type(call.args[0]).__name__ == "HierarchyLevel"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [None, "display", "filter", "comparison"])
async def test_create_level_stores_a_compatible_declaration(client, role):
    mock_db = make_mock_db()
    hierarchy = _hierarchy()
    body = _create_body("year_month_integer")
    if role is not None:
        body["attributes"] = [{"attribute_id": str(uuid.uuid4()), "attribute_source": "physical_column", "role": role}]
        mock_db.scalar = AsyncMock(return_value=uuid.uuid4())
    with _Enter(_patches(mock_db, hierarchy)):
        resp = await client.post(
            f"{PREFIX}/hierarchies/{hierarchy.id}/levels", json=body,
        )
    assert resp.status_code == 201, resp.text
    assert _added_level(mock_db).key_encoding == "year_month_integer"
    attributes = [call.args[0] for call in mock_db.add.call_args_list
                  if type(call.args[0]).__name__ == "HierarchyLevelAttribute"]
    assert [attribute.role for attribute in attributes] == ([] if role is None else [role])


@pytest.mark.asyncio
@pytest.mark.parametrize("calendar", ["standard", "fiscal"])
async def test_pw4_03_generate_date_declares_only_gregorian_components(client, calendar):
    mock_db = make_mock_db()
    hierarchy = _hierarchy()
    table_id = uuid.uuid4()
    source = types.SimpleNamespace(
        resolved=types.SimpleNamespace(
            ref=types.SimpleNamespace(data_type="date", name="business_date"),
            table=types.SimpleNamespace(id=table_id),
        ),
        expression='"f"."business_date"', referenced_column_ids=[],
    )
    attribute = {
        "id": str(uuid.uuid4()), "name": "component", "table_id": str(table_id),
        "table_name": "facts", "data_type": "integer", "source": "user_defined_attribute",
    }
    patches = _patches(mock_db, hierarchy) + [
        patch("src.api.hierarchies._resolve_sql_attribute", new=AsyncMock(return_value=source)),
        patch("src.api.hierarchies._resolve_generated_uda_names", new=AsyncMock(return_value={})),
        patch("src.api.hierarchies._create_generated_uda", new=AsyncMock(
            side_effect=lambda *_args, **_kwargs: types.SimpleNamespace(id=uuid.uuid4()))),
        patch("src.api.hierarchies._generated_ref", new=AsyncMock(return_value=attribute)),
    ]
    with _Enter(patches):
        resp = await client.post(f"{PREFIX}/hierarchies/generate-date", json={
            "name": "Dates", "source_attribute_id": str(uuid.uuid4()),
            "source_attribute_source": "physical_column", "template": "y_m_d",
            "calendar_type": calendar, "fiscal_year_start_month": 4 if calendar == "fiscal" else None,
        })
    assert resp.status_code == 201, resp.text
    levels = [call.args[0] for call in mock_db.add.call_args_list
              if type(call.args[0]).__name__ == "HierarchyLevel"]
    assert {level.time_unit: level.key_encoding for level in levels} == {
        "year": "year_integer" if calendar == "standard" else None,
        "month": "month_integer" if calendar == "standard" else None,
        "day": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hierarchy_overrides", "key_type", "encoding", "time_unit"),
    [
        ({"date_config": None}, "INTEGER", "year_month_integer", "month"),
        ({"calendar_type": "fiscal"}, "INTEGER", "year_month_integer", "month"),
        ({"dimension_kind": "geo"}, "INTEGER", "year_month_integer", "month"),
        ({}, "VARCHAR", "year_month_integer", "month"),
        ({}, "INTEGER", "year_month_text_dash", "month"),
        ({}, "INTEGER", "year_month_integer", "quarter"),
    ],
)
async def test_create_level_refuses_an_incompatible_declaration(
    client, hierarchy_overrides, key_type, encoding, time_unit,
):
    mock_db = make_mock_db()
    hierarchy = _hierarchy(**hierarchy_overrides)
    with _Enter(_patches(mock_db, hierarchy, key_type=key_type)):
        resp = await client.post(
            f"{PREFIX}/hierarchies/{hierarchy.id}/levels",
            json=_create_body(encoding, time_unit=time_unit),
        )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["field"] == "key_encoding"
    assert not mock_db.add.called


@pytest.mark.asyncio
async def test_create_level_refuses_an_unknown_encoding_name(client):
    mock_db = make_mock_db()
    hierarchy = _hierarchy()
    with _Enter(_patches(mock_db, hierarchy)):
        resp = await client.post(
            f"{PREFIX}/hierarchies/{hierarchy.id}/levels", json=_create_body("yyyyq"),
        )
    assert resp.status_code == 422
    assert not mock_db.add.called


@pytest.mark.asyncio
async def test_changing_the_level_key_withdraws_the_declaration(client):
    mock_db = make_mock_db()
    hierarchy = _hierarchy()
    level = _level()
    with _Enter(_patches(mock_db, hierarchy, level=level)):
        resp = await client.put(
            f"{PREFIX}/hierarchies/{hierarchy.id}/levels/{level.id}",
            json={"key_attribute_id": str(uuid.uuid4())},
        )
    assert resp.status_code == 200, resp.text
    assert level.key_encoding is None


@pytest.mark.asyncio
async def test_changing_the_level_unit_withdraws_the_declaration(client):
    mock_db = make_mock_db()
    hierarchy = _hierarchy()
    level = _level()
    with _Enter(_patches(mock_db, hierarchy, level=level)):
        resp = await client.put(
            f"{PREFIX}/hierarchies/{hierarchy.id}/levels/{level.id}",
            json={"time_unit": "quarter"},
        )
    assert resp.status_code == 200, resp.text
    assert level.key_encoding is None


@pytest.mark.asyncio
async def test_a_level_rename_keeps_and_revalidates_the_declaration(client):
    mock_db = make_mock_db()
    hierarchy = _hierarchy()
    level = _level()
    with _Enter(_patches(mock_db, hierarchy, level=level)):
        resp = await client.put(
            f"{PREFIX}/hierarchies/{hierarchy.id}/levels/{level.id}", json={"name": "Period"},
        )
    assert resp.status_code == 200, resp.text
    assert level.key_encoding == "year_month_integer"


@pytest.mark.asyncio
async def test_an_unrelated_edit_is_not_refused_for_a_stale_declaration(client):
    """Bug-10862: the stored key format no longer fits the key (it is reported
    by hierarchy health). A rename, which does not touch it, is saved."""
    mock_db = make_mock_db()
    hierarchy = _hierarchy()
    level = _level()
    with _Enter(_patches(mock_db, hierarchy, key_type="VARCHAR", level=level)):
        resp = await client.put(
            f"{PREFIX}/hierarchies/{hierarchy.id}/levels/{level.id}", json={"name": "Period"},
        )
    assert resp.status_code == 200, resp.text
    assert level.name == "Period"
    assert level.key_encoding == "year_month_integer"


@pytest.mark.asyncio
async def test_declaring_a_format_that_does_not_fit_the_key_is_still_refused(client):
    """A request that declares a key format is validated against the key."""
    mock_db = make_mock_db()
    hierarchy = _hierarchy()
    level = _level(key_encoding=None)
    with _Enter(_patches(mock_db, hierarchy, key_type="VARCHAR", level=level)):
        resp = await client.put(
            f"{PREFIX}/hierarchies/{hierarchy.id}/levels/{level.id}",
            json={"key_encoding": "year_month_integer"},
        )
    assert resp.status_code == 422
    assert resp.json()["detail"]["field"] == "key_encoding"


@pytest.mark.asyncio
async def test_a_null_declaration_clears_it(client):
    mock_db = make_mock_db()
    hierarchy = _hierarchy()
    level = _level()
    with _Enter(_patches(mock_db, hierarchy, level=level)):
        resp = await client.put(
            f"{PREFIX}/hierarchies/{hierarchy.id}/levels/{level.id}", json={"key_encoding": None},
        )
    assert resp.status_code == 200, resp.text
    assert level.key_encoding is None


def _clears_level_encodings(mock_db) -> bool:
    for call in mock_db.execute.call_args_list:
        stmt = call.args[0]
        if getattr(stmt, "table", None) is not None and stmt.table.name == "hierarchy_levels":
            if "key_encoding" in {c.key for c in stmt._values}:
                return True
    return False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"calendar_type": "fiscal", "fiscal_year_start_month": 4},
        {"date_config": {"source_attribute_id": str(uuid.uuid4()), "source_attribute_source": "physical_column"}},
        {"dimension_kind": "geo"},
    ],
)
async def test_changing_the_hierarchy_date_basis_withdraws_level_declarations(client, body):
    mock_db = make_mock_db()
    hierarchy = _hierarchy()
    # A replacement period date has to be a date; the other bodies do not resolve one.
    key_type = "DATE" if "date_config" in body else "INTEGER"
    with _Enter(_patches(mock_db, hierarchy, key_type=key_type)):
        resp = await client.put(f"{PREFIX}/hierarchies/{hierarchy.id}", json=body)
    assert resp.status_code == 200, resp.text
    assert _clears_level_encodings(mock_db)


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_an_integer_column_cannot_be_the_period_date(client):
    mock_db = make_mock_db()
    hierarchy = _hierarchy()
    with _Enter(_patches(mock_db, hierarchy, key_type="INTEGER")):
        resp = await client.put(
            f"{PREFIX}/hierarchies/{hierarchy.id}",
            json={"date_config": {
                "source_attribute_id": str(uuid.uuid4()),
                "source_attribute_source": "physical_column",
            }},
        )
    assert resp.status_code == 422
    assert resp.json()["detail"]["field"] == "date_config"


@pytest.mark.asyncio
async def test_a_hierarchy_rename_keeps_level_declarations(client):
    mock_db = make_mock_db()
    hierarchy = _hierarchy()
    with _Enter(_patches(mock_db, hierarchy)):
        resp = await client.put(f"{PREFIX}/hierarchies/{hierarchy.id}", json={"name": "Dates"})
    assert resp.status_code == 200, resp.text
    assert not _clears_level_encodings(mock_db)
