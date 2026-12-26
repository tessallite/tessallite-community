"""Bug-11571: the model-service create path claims cap victims, never blind-retires.

Real PostgreSQL, two sessions. Creation selects the cold aggregate as its cap
victim; before it retires the victim, a second session commits a refresh claim
(``pending``) or a served-query hit. The stale choice must not overwrite that
change: the victim keeps the other session's state, no retirement event is
written, and creation is refused because the cap is still full.

Test escape: the cap path set ``status='retired'`` on the ORM row, and its unit
tests only mocked the database, so no test raced a second session.
Guard: this module. Tier: T3 (an active refresh retired underneath).

Run with ``TESSALLITE_VERSIONING_DB_URL`` set (see test_versioning_consistency_db).
"""
from __future__ import annotations

import asyncio
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from shared.aggregate_eviction import (
    CapAdmission,
    CapAdmissionBusyError,
    CapAdmissionChangedError,
    claim_cap_admission_victims,
    plan_model_cap_admission,
)
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [pytest.mark.integration]

_TABLES = (
    "aggregate_definitions", "query_logs", "aggregate_lifecycle_events",
    "aggregate_refresh_policies", "refresh_dependencies", "aggregate_refresh_runs",
)
NOW = datetime.now(timezone.utc)


async def _seed(factory):
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import (
        AggregateDefinition, DataTarget, Model, Project, ProjectConnection,
    )
    from shared.security.credential_crypto import encrypt_json

    project_id, model_id, connection_id, target_id, cold_id, warm_id = (
        uuid.uuid4() for _ in range(6)
    )
    async with factory() as db:
        db.add(Project(id=project_id, slug="b11571", display_name="B11571"))
        await db.flush()
        db.add(Model(id=model_id, project_id=project_id, slug="b11571", display_name="Cap race",
                     seed="b11571", max_aggregates=2, predictive_eviction_policy="lru"))
        db.add(ProjectConnection(id=connection_id, project_id=project_id, display_name="Target",
                                 connection_type="postgresql",
                                 encrypted_credentials=encrypt_json({"user": "fixture"}), config={}))
        await db.flush()
        await acquire_model_definition_lock(db, model_id)
        db.add(DataTarget(id=target_id, model_id=model_id, project_connection_id=connection_id,
                          target_type="postgresql", display_name="Target",
                          config={"schema": "aggregates"}))
        await db.flush()
        for identity, hits, age in ((cold_id, 0, 40), (warm_id, 10, 1)):
            db.add(AggregateDefinition(
                id=identity, model_id=model_id, target_id=target_id,
                physical_table_name="b11571_" + identity.hex, target_schema="aggregates",
                grain=[], status="fresh", is_stale=False, creation_reason="demand",
                protected=False, hit_count=hits,
                created_at=NOW - timedelta(days=age), last_refreshed_at=NOW - timedelta(days=age),
            ))
        await db.commit()
    return model_id, cold_id


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("movement", [None, "pending", "hit"])
async def test_cap_victim_changed_by_another_session_is_not_retired(tenant_schema_pool, movement):
    from shared.db.models import AggregateDefinition, AggregateLifecycleEvent
    from src.api.aggregates import _enforce_max_aggregates

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        model_id, cold_id = await _seed(factory)
        selected, published = asyncio.Event(), asyncio.Event()
        outcome: object = None
        async with factory() as db:
            execute = db.execute
            paused = False

            async def after_selection(statement, *args, **kwargs):
                nonlocal paused
                result = await execute(statement, *args, **kwargs)
                if (not paused and getattr(statement, "is_select", False)
                        and "FROM aggregate_definitions" in str(statement)):
                    paused = True
                    selected.set()
                    await published.wait()
                return result

            db.execute = after_selection
            task = asyncio.create_task(_enforce_max_aggregates(db, model_id))
            try:
                await asyncio.wait_for(selected.wait(), 3)
                if movement is not None:
                    values = (
                        {"status": "pending", "refresh_prior_status": "fresh"}
                        if movement == "pending"
                        else {"hit_count": AggregateDefinition.hit_count + 1}
                    )
                    async with factory() as rival:
                        await rival.execute(update(AggregateDefinition)
                                            .where(AggregateDefinition.id == cold_id).values(**values))
                        await rival.commit()
                published.set()
                try:
                    outcome = await task
                    await db.commit()
                except (CapAdmissionBusyError, CapAdmissionChangedError) as exc:
                    outcome = exc
                    await db.rollback()
            finally:
                published.set()
                await asyncio.gather(task, return_exceptions=True)

        async with factory() as observer:
            row = await observer.get(AggregateDefinition, cold_id)
            events = list((await observer.execute(select(AggregateLifecycleEvent).where(
                AggregateLifecycleEvent.aggregate_id == cold_id))).scalars())

    if movement is None:
        assert [v.id for v in outcome] == [cold_id]
        assert row.status == "retired"
        assert len(events) == 1
        return
    # The warm aggregate still fills the cap, so the replan needs an eviction.
    assert isinstance(outcome, CapAdmissionChangedError), outcome
    assert row.status == ("pending" if movement == "pending" else "fresh")
    assert events == []


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("runs,admits", [
    (("completed", "failed"), True),
    (("failed", "running"), False),
    ((), False),
])
async def test_bug11677_only_a_failed_latest_refresh_frees_a_held_slot(
    tenant_schema_pool, runs, admits,
):
    """Bug-11677: a refresh-held ``invalid`` row whose latest run failed, with
    nothing running, is retirable; a running or not-yet-run refresh still holds
    its slot. Real PostgreSQL because the latest-run query is the guard."""
    from shared.db.models import AggregateDefinition, AggregateRefreshRun, Model

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        model_id, cold_id = await _seed(factory)
        async with factory() as db:
            await db.execute(update(Model).where(Model.id == model_id).values(max_aggregates=1))
            await db.execute(update(AggregateDefinition).where(AggregateDefinition.id != cold_id)
                             .values(status="retired"))
            await db.execute(update(AggregateDefinition).where(AggregateDefinition.id == cold_id)
                             .values(status="invalid", refresh_prior_status="fresh"))
            for age, status in enumerate(reversed(runs)):
                db.add(AggregateRefreshRun(
                    aggregate_definition_id=cold_id, refresh_mode="full", status=status,
                    started_at=NOW - timedelta(minutes=age + 1),
                ))
            await db.commit()
        async with factory() as db:
            model = await db.get(Model, model_id)
            if admits:
                plan = await plan_model_cap_admission(db, model)
                assert plan.outcome is CapAdmission.EVICTION
                assert [v.id for v in plan.victims] == [cold_id]
            else:
                with pytest.raises(CapAdmissionBusyError):
                    await plan_model_cap_admission(db, model)


async def _seed_failed_hold(factory):
    """cap=1, the only unprotected aggregate held ``invalid`` by a failed refresh."""
    from shared.db.models import AggregateDefinition, AggregateRefreshRun, Model

    model_id, cold_id = await _seed(factory)
    async with factory() as db:
        await db.execute(update(Model).where(Model.id == model_id).values(max_aggregates=1))
        await db.execute(update(AggregateDefinition).where(AggregateDefinition.id != cold_id)
                         .values(status="retired"))
        await db.execute(update(AggregateDefinition).where(AggregateDefinition.id == cold_id)
                         .values(status="invalid", refresh_prior_status="fresh"))
        db.add(AggregateRefreshRun(aggregate_definition_id=cold_id, refresh_mode="full",
                                   status="failed", started_at=NOW - timedelta(minutes=5)))
        await db.commit()
    return model_id, cold_id


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("owns_lock", [True, False])
async def test_refresh_lock_ownership_after_planning_controls_retirement(tenant_schema_pool, owns_lock):
    """Bug-12002/11677/11834: live lock ownership excludes retirement;
    abandoned running history without that ownership does not."""
    from shared.aggregate_refresh_lock import aggregate_refresh_lock
    from shared.db.models import AggregateDefinition, AggregateLifecycleEvent, AggregateRefreshRun, Model

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        model_id, cold_id = await _seed_failed_hold(factory)
        async with factory() as db:
            model = await db.get(Model, model_id)
            plan = await plan_model_cap_admission(db, model)
            assert [v.id for v in plan.victims] == [cold_id]
            async with factory() as rival:
                async with (aggregate_refresh_lock(rival, cold_id) if owns_lock else nullcontext()):
                    rival.add(AggregateRefreshRun(aggregate_definition_id=cold_id,
                                                  refresh_mode="full", status="running"))
                    # A real refresh holds its dedicated lock across commits.
                    await rival.commit()
                    if owns_lock:
                        with pytest.raises(CapAdmissionBusyError):
                            await claim_cap_admission_victims(db, model, plan, NOW)
                        await db.rollback()
                    else:
                        victims = await claim_cap_admission_victims(db, model, plan, NOW)
                        assert [victim.id for victim in victims] == [cold_id]
                        await db.commit()
        async with factory() as observer:
            row = await observer.get(AggregateDefinition, cold_id)
            events = list((await observer.execute(select(AggregateLifecycleEvent).where(
                AggregateLifecycleEvent.aggregate_id == cold_id))).scalars())
    assert row.status == ("invalid" if owns_lock else "retired")
    assert row.retired_at == (None if owns_lock else NOW)
    # This primitive only claims metadata. The caller records an event after
    # admitting a replacement, so a busy claim must never create one.
    assert events == []
