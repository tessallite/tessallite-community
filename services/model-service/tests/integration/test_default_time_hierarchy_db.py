"""The model's default time hierarchy: one per model, a time hierarchy only.

Real Postgres, real handlers. The modeller marks one time hierarchy as the
default; choosing another moves the mark; a hierarchy that is not (or is no
longer) a time hierarchy cannot carry it; the mark is part of the saved model.

Skipped unless ``TESSALLITE_VERSIONING_DB_URL`` points at a reachable Postgres.
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from shared.auth.middleware import CurrentUser
from shared.db.models import HierarchyDefinition, Model, Project
from shared.model_snapshot.serialiser import snapshot_model
from shared.schemas.pydantic_models import HierarchyCreate, HierarchyUpdate
from src.api.hierarchies import create_hierarchy, list_hierarchies, update_hierarchy

from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no DB URL configured"),
]

# Reads the draft list as a model author.
_USER = CurrentUser(
    tenant_id="acme", raw_token="t", user_id="u@test", email="u@test", role="tenant_admin",
)


@asynccontextmanager
async def _model(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model = uuid.uuid4(), uuid.uuid4()
            db.add(Project(id=project, slug=f"p-{project.hex[:8]}", display_name="P"))
            db.add(Model(
                id=model, project_id=project, slug=f"m-{model.hex[:8]}",
                display_name="M", seed=uuid.uuid4().hex,
            ))
            await db.commit()

            async def _tenant_db(_tenant_id):
                yield db

            async def _no_persona(*_a, **_k):
                return None

            with (
                patch("src.api.hierarchies.get_tenant_db", new=_tenant_db),
                patch("src.api.hierarchies.enforce_model_scope", new=lambda *a, **k: None),
                patch("src.api.hierarchies.resolve_effective_persona", new=_no_persona),
            ):
                yield db, project, model


async def _create(project, model, name, *, kind="time", default=False):
    return await create_hierarchy(
        project, model,
        HierarchyCreate(name=name, type="explicit", dimension_kind=kind,
                        is_default_time=default),
        current_user=_USER,
    )


async def _defaults(db, model) -> set[str]:
    db.expire_all()
    rows = await db.execute(
        select(HierarchyDefinition.name).where(
            HierarchyDefinition.model_id == model,
            HierarchyDefinition.is_default_time.is_(True),
        )
    )
    return set(rows.scalars().all())


async def test_choosing_a_default_time_hierarchy_moves_the_mark(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, project, model):
        order = await _create(project, model, "Order Calendar", default=True)
        ship = await _create(project, model, "Ship Calendar")
        assert order.is_default_time is True and ship.is_default_time is False
        assert await _defaults(db, model) == {"Order Calendar"}

        updated = await update_hierarchy(
            project, model, ship.id, HierarchyUpdate(is_default_time=True),
            current_user=_USER,
        )
        assert updated.is_default_time is True
        assert await _defaults(db, model) == {"Ship Calendar"}

        # Creating a third one as the default moves it again.
        await _create(project, model, "Fiscal", default=True)
        assert await _defaults(db, model) == {"Fiscal"}

        listed = await list_hierarchies(
            project, model, persona_id=None, deployed_only=False,
            current_user=_USER, _=None,
        )
        assert {h.name: h.is_default_time for h in listed} == {
            "Order Calendar": False, "Ship Calendar": False, "Fiscal": True,
        }


async def test_the_modeller_can_clear_the_choice(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, project, model):
        order = await _create(project, model, "Order Calendar", default=True)
        await update_hierarchy(
            project, model, order.id, HierarchyUpdate(is_default_time=False),
            current_user=_USER,
        )
        assert await _defaults(db, model) == set()


async def test_only_a_time_hierarchy_can_be_the_default(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, project, model):
        await _create(project, model, "Order Calendar", default=True)
        with pytest.raises(HTTPException) as refused:
            await _create(project, model, "Geography", kind="geo", default=True)
        assert refused.value.status_code == 422
        assert refused.value.detail["field"] == "is_default_time"
        await db.rollback()

        geo = await _create(project, model, "Geography", kind="geo")
        with pytest.raises(HTTPException) as refused:
            await update_hierarchy(
                project, model, geo.id, HierarchyUpdate(is_default_time=True),
                current_user=_USER,
            )
        assert refused.value.status_code == 422
        await db.rollback()
        # The refused requests changed nothing.
        assert await _defaults(db, model) == {"Order Calendar"}


async def test_a_hierarchy_that_stops_being_a_time_hierarchy_loses_the_mark(
    tenant_schema_pool,
):
    async with _model(tenant_schema_pool) as (db, project, model):
        order = await _create(project, model, "Order Calendar", default=True)
        updated = await update_hierarchy(
            project, model, order.id, HierarchyUpdate(dimension_kind="entity"),
            current_user=_USER,
        )
        assert updated.is_default_time is False
        assert await _defaults(db, model) == set()


async def test_the_choice_is_part_of_the_saved_model(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, project, model):
        await _create(project, model, "Order Calendar")
        await _create(project, model, "Ship Calendar", default=True)
        snapshot = await snapshot_model(model, db)
        assert {h["name"]: h["is_default_time"] for h in snapshot["hierarchies"]} == {
            "Order Calendar": False, "Ship Calendar": True,
        }
