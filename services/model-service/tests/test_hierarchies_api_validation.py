"""
API validation tests for hierarchy generation and preview endpoints.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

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


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["physical_column", "user_defined_attribute"])
async def test_comparison_attribute_requires_one_published_field_of_the_keys_table(source):
    from shared.schemas.domains.hierarchies import HierarchyLevelAttributeCreate
    from src.api.hierarchies import _checked_level_attributes

    db = make_mock_db()
    key_table, other_table, attribute_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    resolved = types.SimpleNamespace(table=types.SimpleNamespace(id=key_table),
                                     ref=types.SimpleNamespace(name="business_period"))
    attribute = HierarchyLevelAttributeCreate(attribute_id=attribute_id, attribute_source=source, role="comparison")
    db.scalar = AsyncMock(return_value=uuid.uuid4())
    with patch("src.api.hierarchies._resolve_attribute", new=AsyncMock(return_value=resolved)):
        result = await _checked_level_attributes(db, project_id=uuid.uuid4(), model_id=TEST_MODEL_ID, key_table_id=key_table, attributes=[attribute])
        assert result == [(attribute_id, source, "comparison")]
        for attrs, table, published, message in [
            ([attribute], other_table, uuid.uuid4(), "table of the level's key"),
            ([attribute], key_table, None, "Publish it as a field first"),
            ([attribute, attribute], key_table, uuid.uuid4(), "chosen twice"),
            ([attribute, attribute.model_copy(update={"attribute_id": uuid.uuid4()})], key_table, uuid.uuid4(), "at most one"),
            ([attribute, attribute.model_copy(update={"role": "display"})], key_table, uuid.uuid4(), "chosen twice"),
        ]:
            db.scalar.return_value = published
            with pytest.raises(HTTPException) as refused:
                await _checked_level_attributes(db, project_id=uuid.uuid4(), model_id=TEST_MODEL_ID, key_table_id=table, attributes=attrs)
            assert refused.value.status_code == 422
            assert refused.value.detail["code"] == "H3"
            assert message in refused.value.detail["message"]
    db.add.assert_not_called()



def _resolved_sql_attr(data_type: str = "date") -> types.SimpleNamespace:
    return types.SimpleNamespace(
        resolved=types.SimpleNamespace(
            ref=types.SimpleNamespace(name="src_attr", data_type=data_type),
            table=types.SimpleNamespace(id=uuid.uuid4()),
        ),
        expression="src_attr",
        referenced_column_ids=[],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", " \t\n", None])
async def test_hierarchy_and_level_writes_refuse_empty_names(client, name):
    """Guard Bug-14710 across authoring and generation request bodies."""
    hierarchy = f"{PREFIX}/hierarchies/{uuid.uuid4()}"
    attribute = str(uuid.uuid4())
    generate = {"source_attribute_id": attribute, "name": name}
    segment = {"source_attribute_id": attribute, "name": "Account path"}
    requests = (
        ("POST", f"{PREFIX}/hierarchies", {"name": name, "type": "explicit"}, ("name",)),
        ("PUT", hierarchy, {"name": name}, ("name",)),
        ("POST", f"{hierarchy}/levels", {
            "name": name, "ordinal": 0, "key_attribute_id": attribute,
            "key_attribute_source": "physical_column",
        }, ("name",)),
        ("PUT", f"{hierarchy}/levels/{uuid.uuid4()}", {"name": name}, ("name",)),
        ("POST", f"{PREFIX}/hierarchies/generate-date", {**generate, "template": "y_m_d"}, ("name",)),
        ("POST", f"{PREFIX}/hierarchies/generate-segment", {**generate, "mode": "delimiter"}, ("name",)),
        ("POST", f"{PREFIX}/hierarchies/generate-segment", {
            **segment, "mode": "delimiter", "delimiter": "-", "levels": [{"name": name}, {"name": "Leaf"}],
        }, ("levels", 0, "name")),
        ("POST", f"{PREFIX}/hierarchies/generate-segment", {
            **segment, "mode": "positional", "segments": [
                {"name": name, "start": 1, "length": 2},
                {"name": "Leaf", "start": 3, "length": 2},
            ],
        }, ("segments", 0, "name")),
    )
    for method, url, body, location in requests:
        response = await client.request(method, url, json=body)
        assert response.status_code == 422, response.text
        assert ["body", *location] in [error["loc"] for error in response.json()["detail"]]


@pytest.mark.asyncio
async def test_update_hierarchy_applies_name_type_kind_description(client):
    """PUT /hierarchies/{id} applies name / type / dimension_kind / description.

    Phase 8.0 parity fix — the frontend Edit Hierarchy flow depends on
    this endpoint accepting all four fields and returning the updated
    detail payload. Locks the contract.
    """
    mock_db = make_mock_db()
    hierarchy_id = uuid.uuid4()

    # Mutable stand-in for the HierarchyDefinition row — SimpleNamespace
    # attributes are mutated in place by update_hierarchy().
    hierarchy = types.SimpleNamespace(
        id=hierarchy_id,
        model_id=TEST_MODEL_ID,
        name="Old Name",
        type="explicit",
        dimension_kind=None,
        description=None,
        segment_config=None,
        date_config=None,
        calendar_type=None,
        is_default_time=False,
    )

    detail_payload = {
        "id": str(hierarchy_id),
        "model_id": str(TEST_MODEL_ID),
        "name": "New Name",
        "type": "explicit",
        "dimension_kind": "geo",
        "description": "Updated desc",
        "levels": [],
        "segment_config": None,
        "date_config": None,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }

    body = {
        "name": "New Name",
        "type": "explicit",
        "dimension_kind": "geo",
        "description": "Updated desc",
    }

    with (
        patch("src.api.hierarchies.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.hierarchies.ensure_model_in_project",
            new=AsyncMock(return_value=make_model()),
        ),
        patch(
            "src.api.hierarchies._load_hierarchy_or_404",
            new=AsyncMock(return_value=hierarchy),
        ),
        patch(
            "src.api.hierarchies._hierarchy_detail",
            new=AsyncMock(return_value=detail_payload),
        ),
    ):
        resp = await client.put(
            f"{PREFIX}/hierarchies/{hierarchy_id}", json=body
        )

    assert resp.status_code == 200, resp.text
    # The handler mutated the row before commit.
    assert hierarchy.name == "New Name"
    assert hierarchy.type == "explicit"
    assert hierarchy.dimension_kind == "geo"
    assert hierarchy.description == "Updated desc"
    # Response bubbles through _hierarchy_detail().
    assert resp.json()["name"] == "New Name"
    assert resp.json()["dimension_kind"] == "geo"


@pytest.mark.asyncio
async def test_update_hierarchy_rejects_unsupported_dimension_kind(client):
    """PUT /hierarchies/{id} rejects an unsupported dimension_kind with D2."""
    mock_db = make_mock_db()
    hierarchy_id = uuid.uuid4()
    hierarchy = types.SimpleNamespace(
        id=hierarchy_id,
        model_id=TEST_MODEL_ID,
        name="Old Name",
        type="explicit",
        dimension_kind=None,
        description=None,
        segment_config=None,
        date_config=None,
        calendar_type=None,
    )

    with (
        patch("src.api.hierarchies.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.hierarchies.ensure_model_in_project",
            new=AsyncMock(return_value=make_model()),
        ),
        patch(
            "src.api.hierarchies._load_hierarchy_or_404",
            new=AsyncMock(return_value=hierarchy),
        ),
    ):
        resp = await client.put(
            f"{PREFIX}/hierarchies/{hierarchy_id}",
            json={"dimension_kind": "not_a_real_kind"},
        )

    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "D2"
    # Row must not have been mutated.
    assert hierarchy.dimension_kind is None


@pytest.mark.asyncio
async def test_generate_date_rejects_unsupported_template(client):
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=make_model())

    body = {
        "name": "Date H",
        "source_attribute_id": str(uuid.uuid4()),
        "source_attribute_source": "physical_column",
        "template": "bad_template",
    }

    with (
        patch("src.api.hierarchies.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.hierarchies._resolve_sql_attribute", new=AsyncMock(return_value=_resolved_sql_attr("date"))),
    ):
        resp = await client.post(f"{PREFIX}/hierarchies/generate-date", json=body)

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["code"] == "D2"


@pytest.mark.asyncio
async def test_generate_segment_delimiter_requires_two_levels(client):
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=make_model())

    body = {
        "name": "Seg H",
        "source_attribute_id": str(uuid.uuid4()),
        "source_attribute_source": "physical_column",
        "mode": "delimiter",
        "delimiter": "-",
        "levels": [{"name": "OnlyOne"}],
    }

    with (
        patch("src.api.hierarchies.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.hierarchies._resolve_sql_attribute", new=AsyncMock(return_value=_resolved_sql_attr("varchar"))),
    ):
        resp = await client.post(f"{PREFIX}/hierarchies/generate-segment", json=body)

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["code"] == "H2"


@pytest.mark.asyncio
async def test_preview_expand_level_without_parent_key_allowed(client):
    """expand_level > 0 without parent_key should not be rejected — it previews all members at that level."""
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=make_model())
    hierarchy_id = uuid.uuid4()

    levels = [
        types.SimpleNamespace(ordinal=0, name="Region", key_attribute_id=uuid.uuid4(), key_attribute_source="physical_column"),
        types.SimpleNamespace(ordinal=1, name="Country", key_attribute_id=uuid.uuid4(), key_attribute_source="physical_column"),
    ]

    async def fake_resolve_attribute(*args, **kwargs):
        raise HTTPException(status_code=404, detail="not found")

    with (
        patch("src.api.hierarchies.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.hierarchies._load_hierarchy_or_404",
            new=AsyncMock(return_value=types.SimpleNamespace(id=hierarchy_id, name="Geo")),
        ),
        patch("src.api.hierarchies._levels_for_hierarchy", new=AsyncMock(return_value=levels)),
        patch("src.api.hierarchies._resolve_attribute", new=fake_resolve_attribute),
    ):
        resp = await client.get(
            f"{PREFIX}/hierarchies/{hierarchy_id}/preview?sample_size=10&expand_level=1",
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert len(data["warnings"]) > 0


@pytest.mark.asyncio
async def test_preview_returns_warning_when_hierarchy_references_missing_attribute(client):
    mock_db = make_mock_db()
    hierarchy_id = uuid.uuid4()

    levels = [
        types.SimpleNamespace(
            ordinal=0,
            name="Region",
            key_attribute_id=uuid.uuid4(),
            key_attribute_source="physical_column",
        ),
        types.SimpleNamespace(
            ordinal=1,
            name="Country",
            key_attribute_id=uuid.uuid4(),
            key_attribute_source="physical_column",
        ),
    ]

    with (
        patch("src.api.hierarchies.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.hierarchies.ensure_model_in_project", new=AsyncMock(return_value=None)),
        patch(
            "src.api.hierarchies._load_hierarchy_or_404",
            new=AsyncMock(return_value=types.SimpleNamespace(id=hierarchy_id, name="Geo")),
        ),
        patch("src.api.hierarchies._levels_for_hierarchy", new=AsyncMock(return_value=levels)),
        patch(
            "src.api.hierarchies._resolve_attribute",
            new=AsyncMock(side_effect=HTTPException(status_code=404, detail="Attribute not found")),
        ),
    ):
        resp = await client.get(
            f"{PREFIX}/hierarchies/{hierarchy_id}/preview?sample_size=10",
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["members"] == []
    assert any(w["type"] == "invalid_level_attribute" for w in body["warnings"])


@pytest.mark.asyncio
async def test_preview_expands_across_tables_via_the_model_query(client):
    """Bug-9895: a drill whose parent and child levels live in DIFFERENT tables
    now works.

    The physical-scan builder could only expand across tables when the model
    happened to define a direct one-hop join, and otherwise returned
    ``cross_table_preview_not_supported`` with no members. The preview is now a
    projection over the persona model query, so the binder resolves the join
    path and the parent bound is an ordinary equality on the parent level's
    dimension. The warning is unreachable on this path and the members come
    back.
    """
    from ._hierarchy_preview_harness import (
        Routed, entered, get_preview, make_levels, make_persona, preview_patches,
    )

    hierarchy_id = uuid.uuid4()
    routed = Routed(rows_for=lambda sql: [{"country_code": "GB"}])
    patches = preview_patches(
        routed=routed,
        persona=make_persona(),
        levels=make_levels(2, names=["Region", "Country"]),
        hierarchy_id=hierarchy_id,
        level_dims=["region_code", "country_code"],
    )
    with entered(patches):
        resp = await get_preview(
            client, hierarchy_id, "sample_size=10&expand_level=1&parent_key=EMEA",
        )

    body = resp.json()
    assert resp.status_code == 200
    assert "cross_table_preview_not_supported" not in {w["type"] for w in body["warnings"]}
    assert [m["key_value"] for m in body["members"]] == ["GB"]
    assert "CAST(\"region_code\" AS VARCHAR) = 'EMEA'" in routed.sample_sql
