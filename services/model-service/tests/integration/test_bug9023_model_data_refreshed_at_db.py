"""Bug-9023 / Bug-10250: the model data-freshness date on real PostgreSQL.

Owner decision 2026-09-23: the date is the start time of the most recent
scheduled aggregate refresh sweep that refreshed the model, stamped once at the
end of that sweep by ``stamp_model_data_refreshed``. An individual refresh
(``bump_data_epoch``) advances only the epoch. The date never moves backwards,
and a revert never restores it from a snapshot.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from tests.integration.test_versioning_consistency_db import (
    _DB_URL,
    _isolated_schema,
    _seed_model,
)

pytestmark = [pytest.mark.integration]


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_sweep_stamp_sets_date_refresh_does_not_and_revert_keeps_it(tenant_schema_pool):
    from shared.db.models import Model
    from shared.model_refresh_epoch import bump_data_epoch, stamp_model_data_refreshed
    from shared.model_snapshot.rehydrator import rehydrate_into_live
    from shared.model_snapshot.serialiser import snapshot_model

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            await s.commit()
        async with factory() as s:
            snapshot = await snapshot_model(model_id, s)
        assert "data_refreshed_at" not in snapshot["model"]

        async def _state():
            async with factory() as s:
                return (await s.execute(
                    select(Model.data_epoch, Model.data_refreshed_at)
                    .where(Model.id == model_id)
                )).one()

        # An individual refresh advances the epoch only.
        async with factory() as s:
            await bump_data_epoch(s, model_id)
            await s.commit()
        assert await _state() == (1, None)

        # The sweep stamps its start time once, at its end.
        sweep_started = datetime(2026, 9, 23, 10, 5, tzinfo=timezone.utc)
        async with factory() as s:
            await stamp_model_data_refreshed(s, [model_id, model_id], sweep_started)
            await s.commit()
        assert await _state() == (1, sweep_started)

        # A legacy snapshot carrying another value must not restore it.
        legacy = dict(snapshot)
        legacy["model"] = {**snapshot["model"], "data_refreshed_at": None}
        async with factory() as s:
            await rehydrate_into_live(
                model_id, legacy, s,
                preserve_aggregates=True,
                preserve_pockets=True, restore_governance=False,
                actor="reviewer@test",
            )
            await s.commit()
        assert (await _state())[1] == sweep_started


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_bug10250_an_earlier_sweep_finishing_late_never_moves_the_date_back(tenant_schema_pool):
    """Two overlapping sweeps: the later-started one stamps first. The earlier
    start time must not overwrite it; a rolled-back stamp changes nothing."""
    from shared.db.models import Model
    from shared.model_refresh_epoch import stamp_model_data_refreshed

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            other_id = await _seed_model(s)
            await s.commit()

        async def _date(mid):
            async with factory() as s:
                return (await s.execute(
                    select(Model.data_refreshed_at).where(Model.id == mid)
                )).scalar_one()

        later = datetime(2026, 9, 23, 11, 5, tzinfo=timezone.utc)
        earlier = later - timedelta(hours=1)
        async with factory() as s:
            await stamp_model_data_refreshed(s, [model_id], later)
            await s.commit()
        async with factory() as s:
            await stamp_model_data_refreshed(s, [model_id], earlier)
            await s.commit()
        assert await _date(model_id) == later
        assert await _date(other_id) is None, "only the listed models are stamped"

        async with factory() as s:
            await stamp_model_data_refreshed(s, [model_id], later + timedelta(hours=1))
            await s.rollback()
        assert await _date(model_id) == later
