"""Empty include lists mean "unrestricted" for that object class.

Phase 8.B.1 acceptance bullet — locks the contract that an empty
`included_measure_ids` does NOT block every measure (the "I made a
persona and now nothing is visible" footgun the action plan calls
out). Same semantics for dimensions and hierarchies.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from shared.db.models import Model, Persona

from .conftest import (
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    client,
    make_mock_db,
    make_model,
)
from .result_fakes import FakeResult

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/personas"


def _empty_persona() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        name="Empty",
        slug="empty",
        description=None,
        included_measure_ids=[],
        included_dimension_ids=[],
        included_hierarchy_ids=[],
        no_measure_access=False,
        no_dimension_access=False,
        no_hierarchy_access=False,
        audience_roles=[],
        default_filters={},
        bypass_row_security=False,
        includes_hidden_columns=False,
        created_at=NOW,
        updated_at=NOW,
    )


def _db_with_persona(persona):
    model = make_model()
    db = make_mock_db()
    db.get = AsyncMock(
        side_effect=lambda entity, key: model if entity is Model and key == TEST_MODEL_ID else None
    )

    async def execute(statement, *_args, **_kwargs):
        columns = getattr(statement, "column_descriptions", [])
        if len(columns) == 1 and columns[0]["expr"] is Persona:
            return FakeResult([(persona,)])
        return FakeResult()

    db.execute = AsyncMock(side_effect=execute)
    return db


@pytest.mark.asyncio
async def test_empty_measure_list_resolves_as_unrestricted(client):
    p = _empty_persona()
    measure_id = uuid.uuid4()
    db = _db_with_persona(p)

    with patch("src.api.personas.get_tenant_db", async_gen_from(db)):
        resp = await client.get(
            f"{PREFIX}/{p.id}/resolution?measure_id={measure_id}"
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["measure_allowed"] is True
    assert "unrestricted" in (body["reason"] or "")


@pytest.mark.asyncio
async def test_create_with_no_includes_persists_empty_lists(client):
    model = make_model()
    db = make_mock_db()
    db.get = AsyncMock(side_effect=lambda cls, key: model if cls.__name__ == "Model" else None)

    captured: dict = {}

    def _add(obj):
        captured["obj"] = obj
        if not getattr(obj, "id", None):
            obj.id = uuid.uuid4()
        obj.created_at = NOW
        obj.updated_at = NOW

    db.add = _add

    async def _refresh(obj):
        return None

    db.refresh = _refresh

    with patch("src.api.personas.get_tenant_db", async_gen_from(db)):
        resp = await client.post(
            PREFIX, json={"name": "All-Open", "slug": "all_open"}
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["included_measure_ids"] == []
    assert body["included_dimension_ids"] == []
    assert body["included_hierarchy_ids"] == []
    assert body["audience_roles"] == []
    assert body["default_filters"] == {}


@pytest.mark.asyncio
async def test_no_dimension_access_resolves_as_not_allowed_and_keeps_measures_open(client):
    """The setting, not an empty list, is what means "none"."""
    p = _empty_persona()
    p.no_dimension_access = True
    db = _db_with_persona(p)

    with patch("src.api.personas.get_tenant_db", async_gen_from(db)):
        dimension = await client.get(
            f"{PREFIX}/{p.id}/resolution?dimension_id={uuid.uuid4()}")
        measure = await client.get(f"{PREFIX}/{p.id}/resolution?measure_id={uuid.uuid4()}")

    assert dimension.status_code == 200 and dimension.json()["allowed"] is False, dimension.text
    assert measure.status_code == 200 and measure.json()["measure_allowed"] is True


@pytest.mark.asyncio
async def test_create_with_no_dimension_access_is_stored_and_needs_an_audience(client):
    model = make_model()
    db = make_mock_db()
    db.get = AsyncMock(side_effect=lambda cls, key: model if cls.__name__ == "Model" else None)
    captured: dict = {}

    def _add(obj):
        if type(obj).__name__ == "Persona":
            captured["obj"] = obj
        if not getattr(obj, "id", None):
            obj.id = uuid.uuid4()
        obj.created_at = NOW
        obj.updated_at = NOW

    db.add = _add

    async def _refresh(obj):
        return None

    db.refresh = _refresh
    payload = {"name": "Totals", "slug": "totals", "no_dimension_access": True}
    with patch("src.api.personas.get_tenant_db", async_gen_from(db)):
        # It narrows what is visible, so like an allow-list it must name its audience.
        refused = await client.post(PREFIX, json=payload)
        created = await client.post(PREFIX, json={**payload, "audience_roles": ["analyst"]})

    assert refused.status_code in (400, 422), refused.text
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["no_dimension_access"] is True
    assert body["no_measure_access"] is False and body["no_hierarchy_access"] is False
    assert body["included_dimension_ids"] == []
    assert captured["obj"].no_dimension_access is True


@pytest.mark.asyncio
@pytest.mark.parametrize("field", [
    "included_measure_ids", "included_dimension_ids", "included_hierarchy_ids",
])
@pytest.mark.parametrize("cleared_value", [None, []])
async def test_patch_clears_the_final_include_restriction_and_audience_together(client, field, cleared_value):
    p = _empty_persona()
    setattr(p, field, [str(uuid.uuid4())])
    p.audience_roles = ["analyst"]
    db = _db_with_persona(p)
    with (
        patch("src.api.personas.get_tenant_db", async_gen_from(db)),
        patch("src.api.personas.audit_required", new=AsyncMock()),
    ):
        resp = await client.patch(f"{PREFIX}/{p.id}", json={field: cleared_value, "audience_roles": []})
    assert resp.status_code == 200, resp.text
    assert resp.json()[field] == []
    assert resp.json()["audience_roles"] == []
    assert getattr(p, field) == [] and p.audience_roles == []
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["no_measure_access", "no_dimension_access", "no_hierarchy_access"])
async def test_patch_null_denial_flag_keeps_the_restriction_and_requires_its_audience(client, field):
    p = _empty_persona()
    setattr(p, field, True)
    p.audience_roles = ["analyst"]
    db = _db_with_persona(p)
    with patch("src.api.personas.get_tenant_db", async_gen_from(db)):
        resp = await client.patch(f"{PREFIX}/{p.id}", json={field: None, "audience_roles": []})
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["error_code"] == "PERSONA_EMPTY_AUDIENCE_NARROWING"
    assert getattr(p, field) is True and p.audience_roles == ["analyst"]
    db.commit.assert_not_awaited()
