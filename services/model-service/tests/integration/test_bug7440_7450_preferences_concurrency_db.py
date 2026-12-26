"""Real-PostgreSQL proof for Bug-7440 / Bug-7450 (preference concurrency).

Bug-7440: concurrent recently-used writes for one user and model must never
leave more than ``RECENTLY_USED_CAP`` rows. Bug-7450: a favourite write that
names the desired state is idempotent, and concurrent writes converge on one
row. Both rely on the transaction-scoped per-(user, model) advisory lock,
which a mocked session cannot prove, so this suite skips unless an approved
disposable PostgreSQL URL is supplied.

Run:
    cd tessallite/services/model-service
    TESSALLITE_TESTING=1 \
    TESSALLITE_VERSIONING_DB_URL=postgresql+asyncpg://user:pw@localhost:5432/db \
      pytest tests/integration/test_bug7440_7450_preferences_concurrency_db.py -v
"""
from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from shared.auth.middleware import CurrentUser
from shared.db.models import Model, Project, UserEntityPreference
from shared.schemas.pydantic_models import UserPreferenceToggle
from src.api import preferences

from tests.integration.test_versioning_consistency_db import (  # noqa: E402
    _DB_URL,
    _isolated_schema,
)

pytestmark = [pytest.mark.integration]


@asynccontextmanager
async def _model_fixture(pool):
    async with _isolated_schema(pool=pool) as (factory, _schema):
        project_id, model_id = uuid.uuid4(), uuid.uuid4()
        async with factory() as setup:
            setup.add(Project(
                id=project_id,
                slug=f"pref-p-{project_id.hex[:8]}",
                display_name="Preference concurrency project",
            ))
            setup.add(Model(
                id=model_id,
                project_id=project_id,
                slug=f"pref-m-{model_id.hex[:8]}",
                display_name="Preference concurrency model",
                seed=uuid.uuid4().hex,
            ))
            await setup.commit()

        user = CurrentUser(
            user_id=str(uuid.uuid4()),
            tenant_id="disposable-pref-tenant",
            email="pref-concurrency@example.com",
        )

        async def _tenant_db(_tenant_id):
            async with factory() as session:
                yield session

        with (
            patch("src.api.preferences.get_tenant_db", _tenant_db),
            # Entity existence is not the boundary under test; the KPI ids
            # below are synthetic.
            patch("src.api.preferences._validate_entity_exists", AsyncMock()),
            patch("src.api.preferences.ensure_model_in_project", AsyncMock()),
        ):
            yield factory, project_id, model_id, user


async def _rows(factory, model_id, preference_type):
    async with factory() as verify:
        return (
            await verify.execute(
                select(UserEntityPreference).where(
                    UserEntityPreference.model_id == model_id,
                    UserEntityPreference.preference_type == preference_type,
                )
            )
        ).scalars().all()


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no disposable versioning DB URL configured")
async def test_concurrent_recently_used_never_exceeds_the_cap(tenant_schema_pool):
    cap = preferences.RECENTLY_USED_CAP
    async with _model_fixture(tenant_schema_pool) as (factory, project_id, model_id, user):
        # Fill the list to the cap, then fire a burst of concurrent new uses.
        for _ in range(cap):
            await preferences.record_recently_used(
                project_id, model_id,
                UserPreferenceToggle(entity_type="kpi", entity_id=uuid.uuid4()),
                user,
            )
        burst = [uuid.uuid4() for _ in range(8)]
        results = await asyncio.gather(*[
            preferences.record_recently_used(
                project_id, model_id,
                UserPreferenceToggle(entity_type="kpi", entity_id=eid),
                user,
            )
            for eid in burst
        ])
        assert all(r == {"recorded": True} for r in results)

        rows = await _rows(factory, model_id, "recently_used")
        assert len(rows) == cap, (
            f"Bug-7440: {len(rows)} recently-used rows after a concurrent burst; "
            f"the cap is {cap}"
        )
        # Every burst entity was recorded after the pre-fill, so the burst is
        # exactly the newest part of the list.
        assert set(burst) <= {r.entity_id for r in rows}


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no disposable versioning DB URL configured")
async def test_favourite_with_desired_state_is_idempotent_and_converges(tenant_schema_pool):
    async with _model_fixture(tenant_schema_pool) as (factory, project_id, model_id, user):
        kpi_id = uuid.uuid4()
        want_on = UserPreferenceToggle(entity_type="kpi", entity_id=kpi_id, favourited=True)
        want_off = UserPreferenceToggle(entity_type="kpi", entity_id=kpi_id, favourited=False)

        # Five concurrent "make it a favourite" writes (tabs, retries).
        results = await asyncio.gather(*[
            preferences.toggle_favourite(project_id, model_id, want_on, user)
            for _ in range(5)
        ])
        assert results == [{"favourited": True}] * 5
        assert len(await _rows(factory, model_id, "favourite")) == 1

        # A retry of the same request does not flip it back.
        assert await preferences.toggle_favourite(
            project_id, model_id, want_on, user,
        ) == {"favourited": True}
        assert len(await _rows(factory, model_id, "favourite")) == 1

        # Removing is idempotent too.
        for _ in range(2):
            assert await preferences.toggle_favourite(
                project_id, model_id, want_off, user,
            ) == {"favourited": False}
        assert await _rows(factory, model_id, "favourite") == []
