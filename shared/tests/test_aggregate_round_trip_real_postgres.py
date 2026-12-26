"""Opt-in round-trip build verification against a scratch PostgreSQL.

TESSALLITE_ROUND_TRIP_TEST_DB_URL names a database the test may create and drop
schemas in (for example the one .github/scripts/ci_runtime_db.sh exports).
"""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio

from shared.aggregate_round_trip import (
    AggregateRoundTripMismatch, RoundTripCheck, check_cross_database_build,
)
from shared.tests.real_pg import require_real_pg_urls


@pytest_asyncio.fixture
async def pg_target(monkeypatch):
    import asyncpg
    from sqlalchemy.engine import make_url
    from shared import source_executor

    (dsn,) = require_real_pg_urls("TESSALLITE_ROUND_TRIP_TEST_DB_URL")
    url = make_url(dsn)
    host, port, database = url.host or "127.0.0.1", url.port or 5432, url.database
    user, password = url.username, url.password
    schema = "roundtrip_" + uuid4().hex
    conn = await asyncpg.connect(
        host=host, port=port, database=database, user=user, password=password,
    )
    try:
        await conn.execute(f'CREATE SCHEMA "{schema}"')

        async def endpoint(*args, **kwargs):
            return host, port, database

        monkeypatch.setattr(source_executor, "_decrypt", lambda blob: {"user": user, "password": password})
        monkeypatch.setattr(source_executor, "_resolve_source_db_endpoint_scoped", endpoint)
        monkeypatch.setattr(source_executor, "_pool_scope", lambda *args, **kwargs: schema)
        target = SimpleNamespace(
            connection_type="postgresql", encrypted_credentials=b"test", config={},
            id=uuid4(), project_id=uuid4(),
        )
        yield conn, schema, target
    finally:
        await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored, error", [
    ([("A", "10"), ("B", "20")], None),
    ([("A", "11"), ("B", "19")], "key/value"),
    ([("A", "20"), ("B", "10")], "key/value"),
    ([("A", "30")], "row count"),
    ([("A", "10"), ("A", "10"), ("B", "20")], "row count"),
])
async def test_stored_rows_are_checked_through_real_executor(pg_target, stored, error):
    conn, schema, target = pg_target
    await conn.execute(f'CREATE TABLE "{schema}"."agg" ("key" text, "amount" numeric(18, 2))')
    await conn.executemany(
        f'INSERT INTO "{schema}"."agg" VALUES ($1, $2::numeric)', stored,
    )

    check = RoundTripCheck([("key", "TEXT"), ("amount", "NUMERIC(18, 2)")], "postgresql")
    check.observe([
        {"key": "A", "amount": Decimal("10")},
        {"key": "B", "amount": Decimal("20")},
    ])
    action = check_cross_database_build(target, check, schema, "agg", aggregate="agg")
    if error:
        with pytest.raises(AggregateRoundTripMismatch, match=error):
            await action
    else:
        await action


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["create", "refresh"])
async def test_exact_sum_carries_into_whole_digits(pg_target, phase):
    from services.optimizer.src.ddl import postgres_ddl as creator
    from services.scheduler.src.ddl import postgres_ddl as refresher
    from shared.semantic.grain_resolver import ResolvedAggregateLayout, ResolvedMeasureCol
    from shared.semantic.materialization_plan import MaterializationPlan, render_materialization_plan
    from shared.source_executor import bulk_insert_batched

    conn, schema, target = pg_target
    column = ResolvedMeasureCol(
        measure_id=uuid4(), measure_name="amount", stat_type="sum", aggregation_function="sum",
        source_table_id=uuid4(), source_column_name="amount", physical_col_name="amount__sum",
        source_data_type="NUMERIC(38,38)",
    )
    query = """
        SELECT SUM(amount::numeric(38,38)) AS amount__sum, COUNT(*) AS __row_count__count
        FROM (VALUES (1, 0.5), (1, 0.5), (2, 0.75),
                     (2, 0.50000000000000000000000000000000000001)) AS facts(k, amount)
        GROUP BY k
    """
    args = dict(target_schema=schema, physical_table_name="agg", compiled_query_sql=query,
                transpile_select=False)
    if phase == "create":
        ddl = creator.build_pg_select_and_create(
            source_from_sql=None, grain=[], measures=[], measure_cols=[column], **args,
        )
    else:
        ddl = refresher.build_pg_select_and_create(
            from_clause=None, alias_by_table_id={},
            layout=ResolvedAggregateLayout(grain_cols=[], measure_cols=[column]), **args,
        )
    drop, create, select, definitions = ddl
    plan = render_materialization_plan(
        MaterializationPlan(drop, create, column_defs=tuple(definitions)),
        target_connector="postgresql",
    )
    for statement in plan.statements:
        await conn.execute(statement)
    rows = [dict(row) for row in await conn.fetch(select)]
    check = RoundTripCheck(plan.column_defs, "postgresql")
    check.observe(rows)
    await bulk_insert_batched(
        target, schema, "agg", [name for name, _ in plan.column_defs], rows,
        column_types=list(plan.column_defs),
    )
    await check_cross_database_build(target, check, schema, "agg", aggregate="agg")
    values = await conn.fetch(f'SELECT amount__sum FROM "{schema}"."agg" ORDER BY amount__sum')
    assert [row[0] for row in values] == [Decimal("1"), Decimal("1.25000000000000000000000000000000000001")]
