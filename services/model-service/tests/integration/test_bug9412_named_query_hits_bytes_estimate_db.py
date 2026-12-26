"""Bug-9412: Named Query serves are their own bucket; bytes avoided is an estimate.

Real PostgreSQL. ``get_model_metrics`` (Model Health) and ``analytics_summary``
(Usage Analytics) run their real SQL against QueryLog rows in an isolated
schema; only ``get_tenant_db`` and the project gate are pointed at it.

Guards:
- a live materialised Named Query serve (route_type="named_query") is counted
  as ``named_query_hits`` on both endpoints and is NOT folded into
  ``source_hits``; a cache re-serve of it stays a cache hit;
- ``bytes_avoided`` is None (unknown, shown as a dash) when accelerated queries
  ran but none has a source baseline, and a number when one has;
- the Usage Analytics route-execution average is published under the name
  ``avg_route_execution_ms``.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest

from src.auth.middleware import CurrentUser
from tests.integration.test_versioning_consistency_db import (
    _DB_URL,
    _isolated_schema,
    _seed_model,
)

pytestmark = [pytest.mark.integration]

_TABLES = (
    "query_logs",
    "query_miss_logs",
    "aggregate_definitions",
    "aggregate_refresh_runs",
    "aggregate_refresh_policies",
    "pocket_definitions",
    "pocket_refresh_runs",
    "aggregate_lifecycle_events",
    "route_logs",
    "user_access_bindings",
)

_USER = CurrentUser(tenant_id="t", user_id="admin@x.com", email="admin@x.com", role="tenant_admin")


@contextmanager
def _endpoints(factory):
    from src.api import analytics, metrics

    async def _tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    with (
        patch.object(metrics, "get_tenant_db", _tenant_db),
        patch.object(analytics, "get_tenant_db", _tenant_db),
        patch.object(analytics, "ensure_model_in_project", new=AsyncMock()),
    ):
        yield


def _log(model_id, route_type, *, fp="fp", ms=10, bytes_=None, cache=None, **fields):
    from shared.db.models import QueryLog

    return QueryLog(
        id=uuid.uuid4(),
        model_id=model_id,
        protocol="jdbc",
        raw_query=fields.pop("raw_query", "SELECT 1"),
        query_fingerprint=fp,
        route_type=route_type,
        execution_ms=ms,
        bytes_processed=bytes_,
        cache_status=cache,
        status="success",
        **fields,
    )


async def _seed_artifacts(db, model):
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import AggregateDefinition, DataTarget, PocketDefinition, ProjectConnection

    await acquire_model_definition_lock(db, model.id)

    connection = ProjectConnection(
        project_id=model.project_id, display_name="Target", connection_type="postgresql",
        encrypted_credentials=b"fixture", config={},
    )
    db.add(connection)
    await db.flush()
    target = DataTarget(
        model_id=model.id, project_connection_id=connection.id,
        target_type="postgresql", display_name="Target", config={"schema": "aggregates"},
    )
    db.add(target)
    await db.flush()
    aggregate = AggregateDefinition(
        model_id=model.id, target_id=target.id, physical_table_name="summary",
        grain=[], status="fresh",
    )
    pocket = PocketDefinition(
        model_id=model.id, target_id=target.id, physical_table_name="slice",
        defining_sql="SELECT 1", status="fresh", query_fingerprint="p", predicate_set_hash="p",
    )
    db.add_all([aggregate, pocket])
    await db.flush()
    return aggregate, pocket


async def _seed(factory, rows_for, *, inventory=False):
    from shared.db.models import Model

    async with factory() as s:
        model = await s.get(Model, await _seed_model(s))
        if inventory:
            aggregate, pocket = await _seed_artifacts(s, model)
        for row in rows_for(model.id):
            if inventory and row.route_type == "aggregate":
                row.aggregate_id = aggregate.id
            if inventory and row.route_type == "pocket":
                row.pocket_id = pocket.id
            s.add(row)
        await s.commit()
        return model.project_id, model.id


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_named_query_serves_are_a_distinct_bucket(tenant_schema_pool):
    from src.api.analytics import analytics_summary
    from src.api.metrics import get_model_metrics

    def rows(mid):
        return [
            _log(mid, "source", fp="A", ms=100, bytes_=1000),
            _log(mid, "aggregate", fp="A", ms=10, bytes_=100),
            _log(mid, "pocket", fp="B", ms=30, bytes_=50),
            _log(mid, "named_query", fp="N", ms=20, bytes_=0),
            _log(mid, "named_query", fp="N", ms=0, bytes_=0, cache="cache_hit"),
            _log(mid, "aggregate", fp="A", ms=0, bytes_=0, cache="cache_hit"),
            _log(mid, "kpi_metadata", fp="KPI", ms=1),
        ]

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _s):
        project_id, model_id = await _seed(factory, rows, inventory=True)
        with _endpoints(factory):
            health = await get_model_metrics(project_id, model_id, 24, _USER, None)
            usage = await analytics_summary(project_id, model_id, 7, _USER, None)

    assert health.total_queries == 6
    assert health.named_query_hits == 1
    assert health.cache_hits == 2
    assert health.aggregate_hits == 1 and health.pocket_hits == 1
    # The Named Query serve is not reported as a source execution.
    assert health.source_hits == 1
    # Owner decision 2026-09-30: the model hit rate counts the Named Query
    # serve as acceleration: (aggregate + pocket + named query) / eligible.
    assert health.eligible_hit_rate == round(3 / 6, 4)
    hour_total = sum(b.named_query_hits for b in health.hourly_volume)
    hour_source = sum(b.source_hits for b in health.hourly_volume)
    assert (hour_total, hour_source) == (1, 1)
    # Source baseline exists for fingerprint A: 1000 - 100 avoided.
    assert health.bytes_avoided == 900

    assert usage.named_query_hits == 1
    # Live, non-raw route executions: (100 + 10 + 30 + 20) / 4.
    assert usage.avg_route_execution_ms == 40.0


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_routing_breakdown_counts_each_route_separately(tenant_schema_pool):
    from shared.query_log_client_kinds import INTERNAL_SPLIT_PROTOCOL
    from src.api.analytics import routing_breakdown

    def rows(mid):
        parent = _log(mid, "composite")
        operand = _log(mid, "aggregate")
        operand.parent_log_id = parent.id
        split_parts = [_log(mid, "source"), _log(mid, "aggregate")]
        for part in split_parts:
            part.protocol = INTERNAL_SPLIT_PROTOCOL
        return [
            _log(mid, "source"),
            _log(mid, "raw"),
            _log(mid, "aggregate"),
            _log(mid, "pocket"),
            _log(mid, "named_query"),
            _log(mid, "composite"),
            _log(mid, "source", cache="cache_hit"),
            _log(mid, "aggregate", cache="cache_hit"),
            _log(mid, "raw", cache="cache_hit"),
            _log(mid, "introspect"),
            _log(mid, "kpi_metadata"),
            parent,
            operand,
            *split_parts,
        ]

    async with _isolated_schema(pool=tenant_schema_pool, tables=("query_logs", "models")) as (factory, _s):
        project_id, model_id = await _seed(factory, rows)
        with _endpoints(factory):
            breakdown = await routing_breakdown(project_id, model_id, 7, _USER, None)

    assert {row.route_type: (row.count, row.pct) for row in breakdown} == {
        "source": (1, 10.0),
        "raw": (1, 10.0),
        "aggregate": (2, 20.0),
        "pocket": (1, 10.0),
        "named_query": (1, 10.0),
        "composite": (1, 10.0),
        "cache": (3, 30.0),
    }


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_bytes_avoided_is_unknown_without_any_source_baseline(tenant_schema_pool):
    from src.api.metrics import get_model_metrics

    def rows(mid):
        return [
            _log(mid, "aggregate", fp="X", ms=10, bytes_=100),
            _log(mid, "pocket", fp="Y", ms=10, bytes_=100),
        ]

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _s):
        project_id, model_id = await _seed(factory, rows, inventory=True)
        with _endpoints(factory):
            health = await get_model_metrics(project_id, model_id, 24, _USER, None)

    assert health.aggregate_hits == 1 and health.pocket_hits == 1
    assert health.bytes_avoided is None
    assert health.pocket_time_saved_ms is None


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_bytes_avoided_is_zero_when_nothing_was_accelerated(tenant_schema_pool):
    from src.api.metrics import get_model_metrics

    def rows(mid):
        return [_log(mid, "source", fp="A", ms=100, bytes_=1000)]

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _s):
        project_id, model_id = await _seed(factory, rows, inventory=True)
        with _endpoints(factory):
            health = await get_model_metrics(project_id, model_id, 24, _USER, None)

    assert health.bytes_avoided == 0


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_saving_keeps_losses_and_separates_pre_build_comparisons(tenant_schema_pool):
    """The returned measured loss carries its share of the window's refresh
    time, and the retirement records that same signed figure per day (Bug-18510)."""
    from shared.aggregate_eviction import MEASURED_SAVING_KEY, claim_unchanged_retirement, retirement_saving
    from shared.db.models import AggregateDefinition, AggregateRefreshRun, Model
    from src.api.analytics import estimated_savings

    now = datetime.now(timezone.utc)
    old_build = now - timedelta(days=10)
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _):
        async with factory() as db:
            model = await db.get(Model, await _seed_model(db))
            aggregate, _ = await _seed_artifacts(db, model)
            db.add_all([
                AggregateRefreshRun(
                    aggregate_definition_id=aggregate.id, refresh_mode="full", status="completed",
                    started_at=old_build, completed_at=old_build + timedelta(seconds=1),
                ),
                AggregateRefreshRun(
                    aggregate_definition_id=aggregate.id, refresh_mode="full", status="completed",
                    started_at=now - timedelta(hours=1),
                    completed_at=now - timedelta(hours=1) + timedelta(seconds=1),
                ),
                _log(model.id, "source", fp="same", ms=200),
                _log(model.id, "aggregate", fp="same", ms=400, aggregate_id=aggregate.id),
                _log(model.id, "source", fp="old", ms=1800, created_at=old_build - timedelta(days=1)),
                _log(model.id, "aggregate", fp="old", ms=300, aggregate_id=aggregate.id),
                _log(model.id, "aggregate", fp="same", ms=1, aggregate_id=aggregate.id, raw_query="SELECT 2"),
                _log(model.id, "aggregate", fp="same", ms=0, aggregate_id=aggregate.id, cache="cache_hit"),
                _log(model.id, "aggregate", aggregate_id=aggregate.id, client_kind="maintenance"),
                _log(model.id, "aggregate", aggregate_id=aggregate.id, created_at=old_build),
            ])
            await db.commit()
        with _endpoints(factory):
            result = await estimated_savings(model.project_id, model.id, 7, _USER, None)
        async with factory() as db:
            retired = await db.get(AggregateDefinition, aggregate.id)
            assert await claim_unchanged_retirement(db, retired, datetime.now(timezone.utc))
            recorded = await retirement_saving(
                db, model.id, aggregate.id, now=datetime.now(timezone.utc), window_days=7,
            )

    assert recorded == {MEASURED_SAVING_KEY: round(-700 / 7, 1)}
    assert result.accelerated_queries == 3
    assert result.time_savings.measured.amount == -700
    assert result.time_savings.measured.matched_runs == 1
    assert result.time_savings.estimated.amount == 1000
    assert result.time_savings.estimated.matched_runs == 1
    assert result.time_savings.estimated.baseline_from == old_build - timedelta(days=1)


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("route", ["aggregate", "pocket"])
async def test_retirement_preserves_route_history_but_ends_savings_and_capacity(tenant_schema_pool, route):
    from shared.aggregate_eviction import claim_unchanged_retirement, load_cap_countable_actives
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import Model
    from shared.pocket.budget import current_pocket_usage
    from src.api.analytics import estimated_savings

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _):
        async with factory() as db:
            model = await db.get(Model, await _seed_model(db))
            aggregate, pocket = await _seed_artifacts(db, model)
            pocket.storage_bytes = 1024
            hit = _log(model.id, route, ms=50)
            if route == "aggregate":
                hit.aggregate_id = aggregate.id
            else:
                hit.pocket_id = pocket.id
            db.add_all([_log(model.id, "source", ms=200), hit])
            await db.commit()

            with _endpoints(factory):
                before = await estimated_savings(model.project_id, model.id, 7, _USER, None)
                assert (before.accelerated_queries, before.total_queries) == (1, 2)
                assert before.time_savings.accelerated_runs == before.matched_queries == 1
                assert before.time_saved_ms == 150

                await acquire_model_definition_lock(db, model.id)
                now = datetime.now(timezone.utc)
                if route == "aggregate":
                    assert await load_cap_countable_actives(db, model) == [aggregate]
                    assert await claim_unchanged_retirement(db, aggregate, now)
                else:
                    assert await current_pocket_usage(model.id, db) == 1024
                    pocket.retired_at = now
                await db.commit()

                after = await estimated_savings(model.project_id, model.id, 7, _USER, None)
                assert (after.accelerated_queries, after.total_queries) == (1, 2)
                assert after.time_savings.accelerated_runs == after.matched_queries == 0
                assert after.time_savings.measured is None
                assert after.time_savings.estimated is None
                if route == "aggregate":
                    assert await load_cap_countable_actives(db, model) == []
                else:
                    assert await current_pocket_usage(model.id, db) == 0


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_top_missed_measures_counts_each_measure_in_the_selected_window(tenant_schema_pool):
    from shared.db.models import QueryMissLog
    from src.api.analytics import analytics_summary, top_measures

    now = datetime.now(timezone.utc)
    old = now - timedelta(days=80)

    def rows(mid):
        return [
            QueryMissLog(model_id=mid, query_fingerprint="a", miss_reason="grain_missing",
                         requested_measures=["revenue", "cost"], occurrence_count=900,
                         first_seen_at=old, last_seen_at=now),
            QueryMissLog(model_id=mid, query_fingerprint="b", miss_reason="grain_missing",
                         requested_measures=["cost"], occurrence_count=30,
                         first_seen_at=old, last_seen_at=now),
            _log(mid, "source", fp="a", created_at=old),
            _log(mid, "source", fp="a", created_at=now),
            _log(mid, "source", fp="b", created_at=now),
            _log(mid, "source", fp="b", created_at=now, cache="cache_hit"),
            _log(mid, "aggregate", fp="a", created_at=now),
        ]

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _):
        project_id, model_id = await _seed(factory, rows)
        with _endpoints(factory):
            measures = await top_measures(project_id, model_id, 7, 10, _USER, None)
            summary = await analytics_summary(project_id, model_id, 7, _USER, None)

    assert [(m.measure_name, m.query_count) for m in measures] == [("cost", 2), ("revenue", 1)]
    assert summary.top_measure == "cost"


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_refresh_health_follows_the_policy_and_preserves_router_staleness(tenant_schema_pool):
    from shared.db.models import AggregateDefinition, AggregateRefreshPolicy, Model
    from src.api.metrics import get_model_metrics

    # Freeze the observation at Wednesday noon. Monday's build is healthy for
    # a weekly schedule and overdue for an enabled daily schedule.
    now = datetime(2026, 5, 6, 12, tzinfo=timezone.utc)
    last_refresh = now - timedelta(hours=60)
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _):
        async with factory() as db:
            model = await db.get(Model, await _seed_model(db))
            weekly, _ = await _seed_artifacts(db, model)
            weekly.last_refreshed_at = last_refresh
            weekly.status = "fresh"
            daily = AggregateDefinition(
                model_id=model.id, target_id=weekly.target_id, physical_table_name="daily",
                status="fresh", is_stale=True, grain=[], last_refreshed_at=last_refresh,
            )
            db.add(daily)
            await db.flush()
            db.add_all([
                AggregateRefreshPolicy(
                    aggregate_definition_id=weekly.id, refresh_mode="scheduled",
                    is_enabled=True, cron_expression="0 0 * * 0",
                ),
                AggregateRefreshPolicy(
                    aggregate_definition_id=daily.id, refresh_mode="scheduled",
                    is_enabled=True, cron_expression="0 0 * * *",
                ),
            ])
            await db.commit()
        with (
            _endpoints(factory),
            patch("src.api.metrics.datetime", wraps=datetime) as clock,
            patch("src.api.metrics.resolve_overdue_grace_seconds", return_value=0),
        ):
            clock.now.return_value = now
            metrics = await get_model_metrics(model.project_id, model.id, 24, _USER, None)

    health = {item.physical_table_name: item for item in metrics.refresh_health}
    assert health["summary"].status == "fresh"
    assert not health["summary"].schedule_overdue
    assert health["daily"].status == "stale"
    assert health["daily"].schedule_overdue


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_saved_build_baseline_still_applies_after_query_history_expires(tenant_schema_pool):
    from types import SimpleNamespace

    from shared.aggregate_eviction import VALUE_PREDICTED
    from shared.db.models import AggregateLifecycleEvent, Model, RouteLog
    from shared.workload_context import workload_context_key
    from src.api.analytics import estimated_savings

    captured = datetime.now(timezone.utc) - timedelta(days=20)
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _):
        async with factory() as db:
            model = await db.get(Model, await _seed_model(db))
            aggregate, _ = await _seed_artifacts(db, model)
            run = _log(model.id, "aggregate", fp="warm", ms=100, aggregate_id=aggregate.id)
            facts = {"input_dialect": "postgres", "resolved_measures": ["sales"]}
            key = workload_context_key(SimpleNamespace(
                query_fingerprint=run.query_fingerprint, raw_query=run.raw_query,
                persona_id=None, protocol=run.protocol, user_identity=None, fact_group_id=None,
                binding_facts=facts,
            ))
            db.add_all([
                AggregateLifecycleEvent(
                    model_id=model.id, aggregate_id=aggregate.id, event_type=VALUE_PREDICTED,
                    occurred_at=captured, payload={"context_baseline_ms": {key: 1000}},
                ),
                run,
            ])
            await db.flush()
            db.add(RouteLog(query_log_id=run.id, route_stage="bind", detail=facts))
            await db.commit()
        with _endpoints(factory):
            result = await estimated_savings(model.project_id, model.id, 7, _USER, None)

    assert result.time_savings.measured is None
    assert result.time_savings.estimated.amount == 900
    assert result.time_savings.estimated.baseline_from == captured
    assert result.time_savings.estimated.matched_runs == 1


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_viewer_gets_safe_model_counts_and_only_own_latency(tenant_schema_pool):
    from shared.db.models import Model, UserAccessBinding
    from src.api.analytics import analytics_summary
    from src.api.metrics import get_model_metrics

    account = uuid.uuid4()
    viewer = CurrentUser(tenant_id="t", user_id="reader@x.com", email="reader@x.com", account_id=account)
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _):
        async with factory() as db:
            model = await db.get(Model, await _seed_model(db))
            aggregate, pocket = await _seed_artifacts(db, model)
            db.add_all([
                UserAccessBinding(project_id=model.project_id, user_identity=viewer.user_id, role="viewer"),
                _log(model.id, "source", ms=160, actor_account_id=account),
                _log(model.id, "aggregate", ms=20, actor_account_id=uuid.uuid4(), aggregate_id=aggregate.id),
                _log(model.id, "pocket", ms=60, actor_account_id=uuid.uuid4(), pocket_id=pocket.id),
            ])
            await db.commit()
        with _endpoints(factory):
            summary = await analytics_summary(model.project_id, model.id, 7, viewer, None)
            metrics = await get_model_metrics(model.project_id, model.id, 24, viewer, None)

    assert summary.total_queries == metrics.total_queries == 3
    assert summary.avg_route_execution_ms == 160
    assert summary.top_measure is None
    assert metrics.aggregate_hits == metrics.pocket_hits == 1
    assert metrics.refresh_health == metrics.top_pockets == metrics.miss_summary == []
    assert metrics.query_byte_savings is None


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_windowed_pocket_time_excludes_cache_and_out_of_window_executions(tenant_schema_pool):
    from shared.db.models import Model, PocketRefreshRun
    from src.api.metrics import get_model_metrics
    from src.api.pockets import pocket_metrics

    now = datetime.now(timezone.utc)
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _):
        async with factory() as db:
            model = await db.get(Model, await _seed_model(db))
            _, pocket = await _seed_artifacts(db, model)
            pocket.storage_bytes = 1024
            pocket.hit_count = 50
            pocket.time_saved_ms_total = 50000
            db.add_all([
                PocketRefreshRun(
                    pocket_definition_id=pocket.id, refresh_mode="full", status="completed",
                    started_at=now - timedelta(hours=2),
                    completed_at=now - timedelta(hours=2) + timedelta(milliseconds=300),
                ),
                _log(model.id, "source", fp="matched", ms=500),
                _log(model.id, "source", fp="matched", ms=9900, created_at=now - timedelta(days=2)),
                _log(model.id, "pocket", fp="matched", ms=50, pocket_id=pocket.id),
                _log(model.id, "pocket", fp="matched", ms=0, pocket_id=pocket.id, cache="cache_hit"),
                _log(model.id, "pocket", fp="unknown", ms=80, pocket_id=pocket.id),
                _log(model.id, "kpi_metadata", fp="KPI", ms=1),
            ])
            await db.commit()

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        with _endpoints(factory), patch("src.api.pockets.get_tenant_db", tenant_db):
            health = await get_model_metrics(model.project_id, model.id, 24, _USER, None)
            pockets = await pocket_metrics(model.project_id, model.id, _USER, None)

    assert pockets.pocket_hit_rate == health.pocket_hit_rate == 0.5
    assert pockets.pocket_time_saved_ms == health.pocket_time_saved_ms == 150
    assert pockets.pocket_time_savings.accelerated_runs == 2
    assert pockets.pocket_time_savings.measured.matched_runs == 1
    assert pockets.pocket_time_savings.estimated is None
