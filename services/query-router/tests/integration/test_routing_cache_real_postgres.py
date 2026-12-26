from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text

from shared.cache.result_cache import ResultCache
from shared.config import bootstrap
from shared.db.models import (
    AggregateColumn, AggregateDefinition, AggregateRefreshPolicy, DataTarget, Measure,
)
from src.api import query_cache
from src.semantic.binder import invalidate_aggregate_inventory, load_active_aggregates
from _fact_group_questions_fixture import execute
from _field_surface_fixture import seed_groups
from test_field_compatibility_persona_surface_real_postgres import _isolated_schema

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.real_snapshot_resolver]


async def test_large_result_returns_normally_without_evicting_small_cached_answer(monkeypatch):
    """Bug-13645. The complete returned response, not source scan bytes, bounds reuse."""
    monkeypatch.setitem(bootstrap._SNAPSHOT, "result.cache_max_bytes", 128 * 1024)
    monkeypatch.setattr(query_cache, "_cache", ResultCache(**query_cache._result_cache_limits()))
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True)
        large_value = "x" * (40 * 1024)
        async with factory() as db:
            await db.execute(
                text(f'INSERT INTO "{schema}".fact_payment VALUES (\'N\', :merchant, 1, 0)'),
                {"merchant": large_value},
            )
            await db.commit()

        small_sql = "SELECT SUM(amount) AS total FROM fieldcompatmodel"
        large_sql = (
            "SELECT merchant, SUM(amount) AS total FROM fieldcompatmodel "
            "GROUP BY merchant ORDER BY merchant"
        )
        small = await execute(factory, ids, small_sql)
        assert small.cache_status is None and small.rows == [{"total": Decimal("31.75")}]
        for _ in range(2):
            large = await execute(factory, ids, large_sql)
            assert large.rows == [
                {"merchant": "Alpha", "total": Decimal("10.50")},
                {"merchant": "Beta", "total": Decimal("20.25")},
                {"merchant": large_value, "total": Decimal(1)},
            ]
            assert large.cache_status is None
        repeated = await execute(factory, ids, small_sql)
        assert repeated.rows == small.rows and repeated.cache_status == "cache_hit"


async def test_warm_aggregate_inventory_reads_committed_child_field_changes():
    """Bug-14411. A newer sibling timestamp cannot mask a committed edit."""
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True)
        newer_timestamp = datetime.now(timezone.utc) + timedelta(days=1)
        async with factory() as db:
            target = DataTarget(
                model_id=ids.model, project_connection_id=ids.connection,
                target_type="postgresql", display_name="Aggregates", config={"schema": schema},
            )
            db.add(target)
            await db.flush()
            fresh = AggregateDefinition(
                model_id=ids.model, target_id=target.id, physical_table_name="fresh_sales", status="fresh",
            )
            pending = AggregateDefinition(
                model_id=ids.model, target_id=target.id, physical_table_name="pending_sales", status="pending",
            )
            db.add_all([fresh, pending])
            await db.flush()
            column = AggregateColumn(
                aggregate_definition_id=fresh.id, measure_id=ids.m_amount,
                physical_col_name="amount__sum", stat_type="sum",
            )
            policy = AggregateRefreshPolicy(
                aggregate_definition_id=fresh.id, cron_expression="0 * * * *",
            )
            db.add_all([column, policy, AggregateRefreshPolicy(
                aggregate_definition_id=pending.id, updated_at=newer_timestamp,
            )])
            (await db.get(Measure, ids.m_fee)).updated_at = newer_timestamp
            await db.commit()
            column_id, policy_id = column.id, policy.id

        async def inventory():
            async with factory() as db:
                (aggregate,) = await load_active_aggregates(ids.model, db)
                return aggregate

        try:
            initial = await inventory()
            assert initial.refresh_policy.cron_expression == "0 * * * *"
            assert initial.columns[0].measure.name == "amount"
            assert initial.columns[0].physical_col_name == "amount__sum"

            async with factory() as db:
                (await db.get(AggregateRefreshPolicy, policy_id)).cron_expression = "15 * * * *"
                await db.commit()
            assert (await inventory()).refresh_policy.cron_expression == "15 * * * *"

            async with factory() as db:
                (await db.get(Measure, ids.m_amount)).name = "adjusted_amount"
                await db.commit()
            assert (await inventory()).columns[0].measure.name == "adjusted_amount"

            async with factory() as db:
                (await db.get(AggregateColumn, column_id)).physical_col_name = "adjusted_amount__sum"
                await db.commit()
            assert (await inventory()).columns[0].physical_col_name == "adjusted_amount__sum"
        finally:
            invalidate_aggregate_inventory(ids.model)
