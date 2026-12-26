"""Focused guards for explicit conformed-dimension authoring."""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from shared.db.models import ConformedDimension, FactGroupDimensionBinding
from shared.schemas.pydantic_models import (
    ConformedDimensionCreate,
    ConformedDimensionUpdate,
    FactGroupDimensionBindingCreate,
    FactGroupDimensionBindingUpdate,
)
from src.api.conformed_dimensions import _identity_or_404, _validate_binding

from .result_fakes import FakeResult


pytestmark = pytest.mark.unit


class _IdentityDB:
    def __init__(self, identity, binding_ids=()):
        self.identity = identity
        self.binding_ids = list(binding_ids)

    async def execute(self, statement):
        text = str(statement)
        if "FROM conformed_dimensions" in text:
            return FakeResult([self.identity])
        if "EXISTS" in text:
            return FakeResult([bool(self.binding_ids)])
        return FakeResult(self.binding_ids)


def test_conformed_contract_retains_only_identity_and_explicit_relationships():
    assert set(ConformedDimensionCreate.model_fields) == {
        "name",
        "display_name",
        "bindings",
    }
    assert set(ConformedDimensionUpdate.model_fields) == {
        "name",
        "display_name",
        "bindings",
    }
    assert set(FactGroupDimensionBindingCreate.model_fields) == {
        "fact_group_id",
        "dimension_id",
    }
    assert set(FactGroupDimensionBindingUpdate.model_fields) == {
        "fact_group_id",
        "dimension_id",
    }
    assert set(ConformedDimension.__table__.columns.keys()) == {
        "id",
        "project_id",
        "owner_model_id",
        "name",
        "display_name",
        "created_at",
        "updated_at",
    }
    assert set(FactGroupDimensionBinding.__table__.columns.keys()) == {
        "id",
        "model_id",
        "fact_group_id",
        "dimension_id",
        "conformed_dimension_id",
        "created_at",
        "updated_at",
    }


@pytest.mark.asyncio
async def test_identity_read_requires_a_binding_in_the_path_model():
    project_id = uuid.uuid4()
    identity = SimpleNamespace(id=uuid.uuid4(), project_id=project_id)
    db = _IdentityDB(identity)

    with pytest.raises(HTTPException) as exc:
        await _identity_or_404(
            db,
            project_id=project_id,
            conformed_dimension_id=identity.id,
            model_id=uuid.uuid4(),
        )

    assert exc.value.status_code == 404
    assert exc.value.detail == "Conformed dimension is not bound to this model"


@pytest.mark.asyncio
async def test_identity_read_accepts_two_bindings_in_one_model():
    project_id = uuid.uuid4()
    identity = SimpleNamespace(id=uuid.uuid4(), project_id=project_id)
    db = _IdentityDB(identity, [uuid.uuid4(), uuid.uuid4()])
    assert await _identity_or_404(
        db, project_id=project_id,
        conformed_dimension_id=identity.id, model_id=uuid.uuid4(),
    ) is identity


@pytest.mark.asyncio
async def test_binding_validation_requires_existing_fact_group_and_dimension():
    body = FactGroupDimensionBindingCreate(
        fact_group_id=uuid.uuid4(),
        dimension_id=uuid.uuid4(),
    )
    calls = []

    async def _ref(_db, model_class, **kwargs):
        calls.append((model_class, kwargs))
        return SimpleNamespace(id=kwargs["ref_id"], source_column_id=uuid.uuid4())

    with patch(
        "src.api.conformed_dimensions.ensure_ref_in_model",
        new=AsyncMock(side_effect=_ref),
    ):
        await _validate_binding(
            object(),
            project_id=uuid.uuid4(),
            model_id=uuid.uuid4(),
            body=body,
            options={body.fact_group_id: {body.dimension_id: "TEXT"}},
        )

    assert [model.__name__ for model, _kwargs in calls] == ["FactGroup", "Dimension"]
    assert [kwargs["field_name"] for _model, kwargs in calls] == [
        "bindings[].fact_group_id",
        "bindings[].dimension_id",
    ]


@pytest.mark.asyncio
async def test_binding_validation_propagates_scoped_foreign_reference_refusal():
    body = FactGroupDimensionBindingCreate(
        fact_group_id=uuid.uuid4(),
        dimension_id=uuid.uuid4(),
    )

    async def _ref(_db, _model_class, **_kwargs):
        raise HTTPException(
            status_code=422,
            detail={"error_code": "BODY_REFERENCE_OUT_OF_SCOPE"},
        )

    with patch(
        "src.api.conformed_dimensions.ensure_ref_in_model",
        new=AsyncMock(side_effect=_ref),
    ):
        with pytest.raises(HTTPException) as exc:
            await _validate_binding(
                object(),
                project_id=uuid.uuid4(),
                model_id=uuid.uuid4(),
                body=body,
            )

    assert exc.value.status_code == 422
    assert exc.value.detail["error_code"] == "BODY_REFERENCE_OUT_OF_SCOPE"


def test_binding_updates_have_no_retired_grain_or_allocation_inputs():
    payload = FactGroupDimensionBindingUpdate.model_validate(
        {
            "fact_group_id": str(uuid.uuid4()),
            "dimension_id": str(uuid.uuid4()),
            "grain_rank": 1,
            "grain_descriptor": {"level": "customer"},
            "compatibility": "allocated",
        }
    )
    assert payload.model_dump() == {
        "fact_group_id": payload.fact_group_id,
        "dimension_id": payload.dimension_id,
    }


@pytest.mark.asyncio
async def test_bug_10481_project_listing_shows_identities_left_without_bindings():
    """A model delete keeps project identities; the project listing must still
    show one whose last binding went, so it can be mapped again."""
    from src.api import conformed_dimensions as api

    statements = []

    class _DB:
        async def execute(self, statement):
            statements.append(str(statement))
            return FakeResult([])

    user = SimpleNamespace(tenant_id="t", email="m@example.com")
    with patch.object(api, "get_tenant_db", lambda _t: _agen(_DB())), \
            patch.object(api, "ensure_model_in_project", AsyncMock()):
        await api.list_conformed_dimensions(
            uuid.uuid4(), uuid.uuid4(), include_project=True, current_user=user)
        await api.list_conformed_dimensions(
            uuid.uuid4(), uuid.uuid4(), include_project=False, current_user=user)

    project_listing, model_listing = statements
    assert "LEFT OUTER JOIN fact_group_dimension_bindings" in project_listing
    assert "LEFT OUTER JOIN" not in model_listing
    assert "fact_group_dimension_bindings.model_id" in model_listing


@pytest.mark.asyncio
async def test_bug_10481_create_with_a_taken_owner_name_returns_409():
    """Bug-13238: the name is unique per owning model; a second one of the same
    owner maps the existing identity instead."""
    from sqlalchemy.exc import IntegrityError

    from src.api import conformed_dimensions as api

    db = AsyncMock()
    db.add = lambda _obj: None
    db.flush = AsyncMock(side_effect=IntegrityError(
        "INSERT", {}, Exception(
            'duplicate key value violates unique constraint '
            '"uq_conformed_dimensions_project_owner_name"')))
    user = SimpleNamespace(tenant_id="t", email="m@example.com")
    with patch.object(api, "get_tenant_db", lambda _t: _agen(db)), \
            patch.object(api, "ensure_model_in_project", AsyncMock()), \
            patch.object(api, "_refuse_name_clash", AsyncMock()), \
            patch.object(api, "acquire_model_definition_lock", AsyncMock()):
        with pytest.raises(HTTPException) as exc_info:
            await api.create_conformed_dimension(
                uuid.uuid4(), uuid.uuid4(),
                ConformedDimensionCreate(name="customer", bindings=[]),
                current_user=user,
            )

    assert exc_info.value.status_code == 409
    assert "customer" in exc_info.value.detail
    db.rollback.assert_awaited()


@pytest.mark.asyncio
async def test_bug_13238_create_records_the_path_model_as_owner():
    from src.api import conformed_dimensions as api

    added = []
    db = AsyncMock()
    db.add = added.append
    model_id = uuid.uuid4()
    user = SimpleNamespace(tenant_id="t", email="m@example.com")
    with patch.object(api, "get_tenant_db", lambda _t: _agen(db)), \
            patch.object(api, "ensure_model_in_project", AsyncMock()), \
            patch.object(api, "_refuse_name_clash", AsyncMock()), \
            patch.object(api, "_response", AsyncMock(return_value="ok")), \
            patch.object(api, "acquire_model_definition_lock", AsyncMock()):
        await api.create_conformed_dimension(
            uuid.uuid4(), model_id, ConformedDimensionCreate(name="region", bindings=[]),
            current_user=user,
        )

    identity = next(row for row in added if isinstance(row, ConformedDimension))
    assert identity.owner_model_id == model_id


@pytest.mark.asyncio
async def test_bug_13238_a_model_uses_one_shared_dimension_per_name():
    from src.api import conformed_dimensions as api

    class _DB:
        def __init__(self, rows):
            self.rows = rows

        async def execute(self, statement):
            return FakeResult(self.rows)

    with pytest.raises(HTTPException) as exc_info:
        await api._refuse_name_clash(
            _DB(["sales"]), model_ids={uuid.uuid4()}, name="region", identity_id=None)
    assert exc_info.value.status_code == 409
    assert "'sales'" in exc_info.value.detail and "'region'" in exc_info.value.detail

    await api._refuse_name_clash(
        _DB([]), model_ids={uuid.uuid4()}, name="region", identity_id=uuid.uuid4())


async def _agen(value):
    yield value
