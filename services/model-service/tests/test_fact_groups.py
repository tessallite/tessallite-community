"""FactGroup authoring keeps membership explicit and intentionally small."""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.db.models import FactGroup, FactGroupTableBinding, Model
from shared.schemas.pydantic_models import FactGroupCreate, FactGroupUpdate

from .conftest import (
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    client,
    make_model,
    make_mock_db,
)
from .result_fakes import FakeResult


pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/fact-groups"


def _table(
    table_id: uuid.UUID,
    *,
    model_id: uuid.UUID = TEST_MODEL_ID,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=table_id,
        model_id=model_id,
        alias="orders",
        display_name="Orders",
    )


def _group(group_id: uuid.UUID, *, model_id: uuid.UUID = TEST_MODEL_ID):
    return types.SimpleNamespace(
        id=group_id,
        model_id=model_id,
        name="Orders",
        slug="orders",
        created_at=NOW,
        updated_at=NOW,
    )


def _scripted_db(*, model, table_rows=(), group=None, binding_rows=()):
    db = make_mock_db()
    stored_bindings = list(binding_rows)

    async def _get(cls, _key):
        return model if cls is Model else None

    db.get = AsyncMock(side_effect=_get)

    async def _execute(statement, *_args, **_kwargs):
        text = str(statement)
        if "JOIN fact_groups" in text and "JOIN fact_group_table_bindings" in text:
            return FakeResult([])
        if "FROM fact_groups" in text:
            return FakeResult([group] if group is not None else [])
        if "DELETE FROM fact_group_table_bindings" in text:
            stored_bindings.clear()
            return FakeResult([])
        if "FROM fact_group_table_bindings" in text:
            return FakeResult(stored_bindings)
        if "model_tables" in text:
            return FakeResult(
                [row for row in table_rows if row.model_id == TEST_MODEL_ID]
            )
        return FakeResult([])

    db.execute = AsyncMock(side_effect=_execute)
    return db


def _stamp_added(captured):
    def _add(obj):
        captured.append(obj)
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = NOW
        if getattr(obj, "updated_at", None) is None:
            obj.updated_at = NOW

    return _add


def test_fact_group_contract_has_only_explicit_membership_fields():
    create_fields = set(FactGroupCreate.model_fields)
    update_fields = set(FactGroupUpdate.model_fields)
    assert create_fields == {"name", "slug", "table_bindings"}
    assert update_fields == {"name", "slug", "table_bindings"}
    assert not hasattr(FactGroup, "anchor_table_id")
    assert not hasattr(FactGroup, "native_grain_json")
    assert not hasattr(FactGroup, "status")
    assert not hasattr(FactGroup, "measure_ids")
    assert not hasattr(FactGroupTableBinding, "role")
    assert not hasattr(FactGroupTableBinding, "population_role")
    assert not hasattr(FactGroupTableBinding, "join_path_hash")


@pytest.mark.asyncio
async def test_create_fact_group_persists_multiple_explicit_table_memberships(client):
    table_ids = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    tables = [_table(table_id) for table_id in table_ids]
    db = _scripted_db(model=make_model(), table_rows=tables)
    added = []
    db.add = _stamp_added(added)

    with (
        patch("src.api.fact_groups.get_tenant_db", async_gen_from(db)),
        patch("src.api.fact_groups.acquire_model_definition_lock", new=AsyncMock()),
        patch("src.api.fact_groups.revalidate_model", new=AsyncMock()),
    ):
        response = await client.post(
            PREFIX,
            json={
                "name": "Orders",
                "table_bindings": [
                    {"model_table_id": str(table_id)} for table_id in table_ids
                ],
            },
        )

    assert response.status_code == 201, response.text
    group = next(item for item in added if isinstance(item, FactGroup))
    bindings = [item for item in added if isinstance(item, FactGroupTableBinding)]
    assert group.name == "Orders"
    assert group.slug == "orders"
    assert {binding.model_table_id for binding in bindings} == set(table_ids)
    assert all(not hasattr(binding, "role") for binding in bindings)


@pytest.mark.asyncio
async def test_create_fact_group_rejects_table_from_another_model(client):
    table_id = uuid.uuid4()
    foreign_table = _table(table_id, model_id=uuid.uuid4())
    db = _scripted_db(model=make_model(), table_rows=[foreign_table])
    db.add = MagicMock()

    with (
        patch("src.api.fact_groups.get_tenant_db", async_gen_from(db)),
        patch("src.api.fact_groups.acquire_model_definition_lock", new=AsyncMock()),
    ):
        response = await client.post(
            PREFIX,
            json={
                "name": "Foreign",
                "table_bindings": [{"model_table_id": str(table_id)}],
            },
        )

    assert response.status_code == 422
    assert "this model" in response.json()["detail"]["message"]
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_patch_fact_group_replaces_membership_without_roles_or_anchor(client):
    old_id = uuid.uuid4()
    new_id = uuid.uuid4()
    group_id = uuid.uuid4()
    new_table = _table(new_id)
    group = _group(group_id)
    old_binding = FactGroupTableBinding(
        id=uuid.uuid4(),
        fact_group_id=group_id,
        model_table_id=old_id,
        created_at=NOW,
        updated_at=NOW,
    )
    db = _scripted_db(
        model=make_model(),
        table_rows=[new_table],
        group=group,
        binding_rows=[old_binding],
    )
    added = []
    db.add = _stamp_added(added)

    with (
        patch("src.api.fact_groups.get_tenant_db", async_gen_from(db)),
        patch("src.api.fact_groups.acquire_model_definition_lock", new=AsyncMock()),
        patch("src.api.fact_groups.assert_no_typed_program_references", new=AsyncMock()),
        # The re-check of the model, and of the models whose composite
        # measures use the group, has its own tests; no composite measure
        # uses this group.
        patch("src.api.fact_groups.revalidate_model", new=AsyncMock()),
        patch(
            "src.api.fact_groups.typed_program_uses",
            new=AsyncMock(return_value=([], [])),
        ),
    ):
        response = await client.patch(
            f"{PREFIX}/{group_id}",
            json={
                "name": "Orders revised",
                "table_bindings": [{"model_table_id": str(new_id)}],
            },
        )

    assert response.status_code == 200, response.text
    assert group.name == "Orders revised"
    replacement = next(item for item in added if isinstance(item, FactGroupTableBinding))
    assert replacement.model_table_id == new_id
    assert not hasattr(replacement, "role")


def test_fact_group_table_binding_schema_does_not_accept_removed_classifications():
    fields = set(FactGroupTableBinding.__table__.columns.keys())
    assert fields == {
        "id",
        "fact_group_id",
        "model_table_id",
        "created_at",
        "updated_at",
    }


def test_fact_group_bindings_reject_duplicate_occurrences_in_one_request():
    table_id = uuid.uuid4()
    with pytest.raises(ValueError, match="duplicate model_table_id"):
        FactGroupCreate.model_validate(
            {
                "name": "Orders",
                "table_bindings": [
                    {"model_table_id": str(table_id)},
                    {"model_table_id": str(table_id)},
                ],
            }
        )


# Bug-10532: only the name/slug unique constraints are reported as a name clash.
@pytest.mark.asyncio
@pytest.mark.parametrize("constraint,expected", [
    ("uq_fact_groups_model_name", "A fact group with this name already exists in the model."),
    ("uq_fact_groups_model_slug", "A fact group with this slug already exists in the model."),
    ("fact_group_table_bindings_model_table_id_fkey", "no longer match the model"),
])
async def test_create_fact_group_integrity_error_is_reported_by_constraint(client, constraint, expected):
    from sqlalchemy.exc import IntegrityError

    table_id = uuid.uuid4()
    db = _scripted_db(model=make_model(), table_rows=[_table(table_id)])
    db.add = _stamp_added([])
    db.commit = AsyncMock(side_effect=IntegrityError(
        "INSERT", {}, Exception(f'violates constraint "{constraint}"'),
    ))

    with (
        patch("src.api.fact_groups.get_tenant_db", async_gen_from(db)),
        patch("src.api.fact_groups.acquire_model_definition_lock", new=AsyncMock()),
        patch("src.api.fact_groups.revalidate_model", new=AsyncMock()),
    ):
        response = await client.post(
            PREFIX,
            json={"name": "Orders", "table_bindings": [{"model_table_id": str(table_id)}]},
        )

    assert response.status_code == 409, response.text
    db.rollback.assert_awaited_once()
    detail = response.json()["detail"]
    assert expected in detail
    if "uq_fact_groups" not in constraint:
        assert "already exists" not in detail
