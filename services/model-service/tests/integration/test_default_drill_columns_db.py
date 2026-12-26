"""The model's default drill-through columns: saved, scoped, kept in the saved model.

Real Postgres, real handlers. The default set is an ordered list of dimensions
of the model itself; a dimension of another model is refused; a deleted
dimension leaves the set; the set is part of the model's snapshot.

Skipped unless ``TESSALLITE_VERSIONING_DB_URL`` points at a reachable Postgres.
"""
from __future__ import annotations

import types
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from shared.db.models import Dimension, Model, Project
from shared.model_snapshot.serialiser import snapshot_model
from shared.schemas.pydantic_models import ModelUpdate
from src.api.dimensions import delete_dimension
from src.api.models import update_model

from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no DB URL configured"),
]

_USER = types.SimpleNamespace(
    tenant_id="acme", raw_token="t", user_id="u@test", email="u@test",
    role="admin", is_embed=False,
)


@asynccontextmanager
async def _model(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            db.add(Project(id=project, slug=f"p-{project.hex[:8]}", display_name="P"))
            for model_id in (model, other):
                db.add(Model(
                    id=model_id, project_id=project, slug=f"m-{model_id.hex[:8]}",
                    display_name="M", seed=uuid.uuid4().hex,
                ))
            await db.flush()
            dims = {}
            for name, owner in (("region", model), ("channel", model), ("foreign", other)):
                dims[name] = uuid.uuid4()
                db.add(Dimension(id=dims[name], model_id=owner, name=name, calc_expression="1"))
            await db.commit()

            async def _tenant_db(_tenant_id):
                yield db

            with (
                patch("src.api.models.get_tenant_db", new=_tenant_db),
                patch("src.api.dimensions.get_tenant_db", new=_tenant_db),
                patch("src.api.models.audit", new=AsyncMock()),
                patch("src.api.models.emit_webhook", new=AsyncMock()),
                patch("src.api.dimensions.enforce_model_scope", new=lambda *a, **k: None),
            ):
                yield db, project, model, dims


async def _stored(db, model) -> list[str] | None:
    db.expire_all()
    return (await db.get(Model, model)).default_drill_dimension_ids


async def test_the_default_set_keeps_the_modellers_order_and_can_be_cleared(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, project, model, dims):
        response = await update_model(
            project, model,
            ModelUpdate(default_drill_dimension_ids=[dims["channel"], dims["region"], dims["channel"]]),
            current_user=_USER,
        )
        assert response.default_drill_dimension_ids == [dims["channel"], dims["region"]]
        assert await _stored(db, model) == [str(dims["channel"]), str(dims["region"])]

        snapshot = await snapshot_model(model, db)
        assert snapshot["model"]["default_drill_dimension_ids"] == [
            str(dims["channel"]), str(dims["region"]),
        ]

        await update_model(
            project, model, ModelUpdate(default_drill_dimension_ids=[]), current_user=_USER,
        )
        assert await _stored(db, model) is None


async def test_a_dimension_of_another_model_is_refused(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, project, model, dims):
        with pytest.raises(HTTPException) as refused:
            await update_model(
                project, model,
                ModelUpdate(default_drill_dimension_ids=[dims["region"], dims["foreign"]]),
                current_user=_USER,
            )
        assert refused.value.status_code in (404, 422)
        await db.rollback()
        assert await _stored(db, model) is None


async def test_a_deleted_dimension_leaves_the_default_set(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, project, model, dims):
        await update_model(
            project, model,
            ModelUpdate(default_drill_dimension_ids=[dims["channel"], dims["region"]]),
            current_user=_USER,
        )
        request = types.SimpleNamespace(headers={"X-Impact-Acknowledged": "true"})
        with (
            patch("shared.semantic.model_validator.revalidate_model", new=AsyncMock()),
            patch("src.dependencies.guard.evaluate_delete_impact", new=AsyncMock()),
        ):
            await delete_dimension(project, model, dims["channel"], request, current_user=_USER)
        assert await _stored(db, model) == [str(dims["region"])]
