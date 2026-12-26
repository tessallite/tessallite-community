"""Real PostgreSQL performance probes for operational-to-artifact joins (P3-C7).

These tests prove feasibility, exactness, inspected plan work, and bounded
elapsed time for local PostgreSQL joins under configured request limits. They
inspect Hash/Merge/Nested Loop nodes and buffer/row counts without a universal
Nested Loop ban. They do not claim Phase 4 candidate proof, selection,
admission, or reuse wiring.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from shared.connector_qualify import quote_table_ref


_DATABASE_URL = os.environ.get("TESSALLITE_PHASE3_COMPOSITE_DB_URL", "").strip()

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not _DATABASE_URL,
        reason="set TESSALLITE_PHASE3_COMPOSITE_DB_URL for operational join probes",
    ),
]


def _positive_env(name: str, default: int) -> int:
    raw = os.environ.get(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer, got {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {raw!r}")
    return value


_ROW_COUNT = _positive_env("TESSALLITE_OPERATIONAL_JOIN_PERF_ROWS", 25_000)
_MAX_MS = _positive_env("TESSALLITE_OPERATIONAL_JOIN_PERF_MAX_MS", 5_000)
_CONCURRENCY = _positive_env("TESSALLITE_OPERATIONAL_JOIN_PERF_CONCURRENCY", 6)


def _sum_mod(row_count: int, modulus: int) -> int:
    """Return sum(g % modulus for g in 1..row_count) without querying PostgreSQL."""
    cycles, remainder = divmod(row_count, modulus)
    return cycles * modulus * (modulus - 1) // 2 + remainder * (remainder + 1) // 2


def _nodes(plan: dict[str, Any]) -> list[dict[str, Any]]:
    found = [plan]
    for child in plan.get("Plans", []):
        found.extend(_nodes(child))
    return found


def _decode_plan(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, list) or not raw or not isinstance(raw[0], dict):
        raise AssertionError(f"unexpected EXPLAIN JSON payload: {type(raw).__name__}")
    plan = raw[0].get("Plan")
    if not isinstance(plan, dict):
        raise AssertionError("EXPLAIN JSON payload has no Plan object")
    return raw[0]


_PLAN_SAMPLES = _positive_env("TESSALLITE_OPERATIONAL_JOIN_PERF_SAMPLES", 1)


async def _best_plan(engine: AsyncEngine, sql: str) -> tuple[dict[str, Any], float]:
    explain = f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}"
    samples: list[tuple[dict[str, Any], float]] = []
    async with engine.connect() as connection:
        async with connection.begin():
            await connection.execute(text(f"SET LOCAL statement_timeout = {_MAX_MS * 2}"))
            # One warmup, then N measured samples (gate default N=1).
            _decode_plan((await connection.execute(text(explain))).scalar_one())
            for _ in range(_PLAN_SAMPLES):
                document = _decode_plan(
                    (await connection.execute(text(explain))).scalar_one()
                )
                elapsed = document.get("Execution Time")
                if not isinstance(elapsed, (int, float)):
                    raise AssertionError("EXPLAIN JSON payload has no Execution Time")
                samples.append((document, float(elapsed)))
    return min(samples, key=lambda sample: sample[1])


def _assert_bounded_plan(
    document: dict[str, Any],
    elapsed_ms: float,
    *,
    expected_rows: int,
    minimum_join_count: int = 1,
) -> dict[str, Any]:
    """Inspect plan nodes and bound elapsed work (P3-C7).

    Hash/Merge joins are preferred when present, but Nested Loop is allowed and
    recorded — the migration plan forbids a universal Nested Loop ban. Exact
    cardinality and the configured statement budget remain the hard gates.
    """
    plan_nodes = _nodes(document["Plan"])
    join_nodes = [
        node
        for node in plan_nodes
        if str(node.get("Node Type", "")).endswith("Join")
    ]
    node_names = [str(node.get("Node Type")) for node in join_nodes]
    scalable = [
        node
        for node in join_nodes
        if node.get("Node Type") in {"Hash Join", "Merge Join"}
    ]
    nested = [node for node in join_nodes if node.get("Node Type") == "Nested Loop"]
    assert len(join_nodes) >= minimum_join_count, (
        f"expected at least {minimum_join_count} join node(s), got {node_names}"
    )
    assert any(node.get("Actual Rows") == expected_rows for node in join_nodes), (
        f"no join produced expected {expected_rows} rows; "
        f"actual={[node.get('Actual Rows') for node in join_nodes]}"
    )
    assert elapsed_ms <= _MAX_MS, (
        f"best PostgreSQL execution was {elapsed_ms:.2f}ms, budget {_MAX_MS}ms; "
        f"joins={node_names}"
    )
    # Shared buffers / rows read are inspected for the evidence record, not
    # hard-gated to a product SLA.
    shared_hits = sum(int(node.get("Shared Hit Blocks") or 0) for node in plan_nodes)
    shared_reads = sum(int(node.get("Shared Read Blocks") or 0) for node in plan_nodes)
    return {
        "join_types": node_names,
        "hash_or_merge_count": len(scalable),
        "nested_loop_count": len(nested),
        "shared_hit_blocks": shared_hits,
        "shared_read_blocks": shared_reads,
        "elapsed_ms": elapsed_ms,
    }


@dataclass(frozen=True, slots=True)
class _Tables:
    engine: AsyncEngine
    operational: str
    aggregate: str
    pocket: str


async def _assert_persistence(
    engine: AsyncEngine,
    *,
    schema: str,
    relation: str,
    expected: str,
) -> None:
    async with engine.connect() as connection:
        result = await connection.execute(
            text(
                "SELECT c.relpersistence FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema AND c.relname = :relation"
            ),
            {"schema": schema, "relation": relation},
        )
        persistence = result.scalar_one()
        if isinstance(persistence, bytes):
            persistence = persistence.decode("ascii")
        assert persistence == expected


@asynccontextmanager
async def _tables(kind: str) -> AsyncIterator[_Tables]:
    suffix = uuid.uuid4().hex
    schema = f"join_perf_{suffix[:12]}"
    operational_name = f"operand_{suffix}"
    aggregate_name = f"agg_{suffix[:12]}"
    pocket_name = f"pocket_{suffix[:12]}"
    operational = quote_table_ref("postgresql", f"workarea.{operational_name}")
    aggregate = quote_table_ref("postgresql", f"{schema}.{aggregate_name}")
    pocket = quote_table_ref("postgresql", f"{schema}.{pocket_name}")
    quoted_schema = quote_table_ref("postgresql", schema)
    engine = create_async_engine(_DATABASE_URL, future=True)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f"CREATE SCHEMA {quoted_schema}"))
            if kind in {"aggregate", "three_way"}:
                await connection.execute(
                    text(
                        f"CREATE UNLOGGED TABLE {operational} "
                        "(region_key INTEGER NOT NULL, operand_value NUMERIC NOT NULL)"
                    )
                )
                await connection.execute(
                    text(
                        f"CREATE TABLE {aggregate} "
                        "(region_key BIGINT NOT NULL, aggregate_value NUMERIC NOT NULL)"
                    )
                )
                operand_modulus = 73 if kind == "three_way" else 97
                aggregate_modulus = 37 if kind == "three_way" else 31
                await connection.execute(
                    text(
                        f"INSERT INTO {operational} SELECT g, g % {operand_modulus} "
                        f"FROM generate_series(1, {_ROW_COUNT}) AS g"
                    )
                )
                aggregate_filter = " WHERE g % 2 = 0" if kind == "three_way" else ""
                await connection.execute(
                    text(
                        f"INSERT INTO {aggregate} SELECT g, g % {aggregate_modulus} "
                        f"FROM generate_series(1, {_ROW_COUNT}) AS g{aggregate_filter}"
                    )
                )
            elif kind == "pocket":
                await connection.execute(
                    text(
                        f"CREATE UNLOGGED TABLE {operational} "
                        "(entity_key UUID NOT NULL, operand_value NUMERIC NOT NULL)"
                    )
                )
                await connection.execute(
                    text(
                        f"CREATE TABLE {pocket} "
                        "(entity_key TEXT NOT NULL, pocket_value NUMERIC NOT NULL)"
                    )
                )
                await connection.execute(
                    text(
                        f"INSERT INTO {operational} SELECT md5(g::text)::uuid, g % 89 "
                        f"FROM generate_series(1, {_ROW_COUNT}) AS g"
                    )
                )
                await connection.execute(
                    text(
                        f"INSERT INTO {pocket} SELECT (md5(g::text)::uuid)::text, g % 43 "
                        f"FROM generate_series(1, {_ROW_COUNT}) AS g"
                    )
                )
            else:
                raise ValueError(f"unknown operational join fixture kind: {kind}")
            if kind == "three_way":
                await connection.execute(
                    text(
                        f"CREATE TABLE {pocket} "
                        "(region_key NUMERIC(20, 0) NOT NULL, pocket_value NUMERIC NOT NULL)"
                    )
                )
                await connection.execute(
                    text(
                        f"INSERT INTO {pocket} SELECT g, g % 19 "
                        f"FROM generate_series(1, {_ROW_COUNT}) AS g WHERE g % 3 = 0"
                    )
                )
            relations = [operational]
            if kind in {"aggregate", "three_way"}:
                relations.append(aggregate)
            if kind in {"pocket", "three_way"}:
                relations.append(pocket)
            for relation in relations:
                await connection.execute(text(f"ANALYZE {relation}"))
        await _assert_persistence(
            engine, schema="workarea", relation=operational_name, expected="u"
        )
        if kind in {"aggregate", "three_way"}:
            await _assert_persistence(
                engine, schema=schema, relation=aggregate_name, expected="p"
            )
        if kind in {"pocket", "three_way"}:
            await _assert_persistence(
                engine, schema=schema, relation=pocket_name, expected="p"
            )
        yield _Tables(engine, operational, aggregate, pocket)
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f"DROP TABLE IF EXISTS {operational}"))
            await connection.execute(
                text(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE")
            )
        await engine.dispose()


async def _exact_result(engine: AsyncEngine, sql: str) -> tuple[int, Decimal]:
    async with engine.connect() as connection:
        row = (await connection.execute(text(sql))).one()
    return int(row[0]), Decimal(row[1])


async def test_aggregate_bigint_joins_unlogged_integer_key_with_bounded_plan():
    async with _tables("aggregate") as tables:
        sql = (
            f"SELECT COUNT(*), SUM(w.operand_value + a.aggregate_value) "
            f"FROM {tables.operational} w JOIN {tables.aggregate} a "
            "ON w.region_key = a.region_key"
        )
        assert await _exact_result(tables.engine, sql) == (
            _ROW_COUNT,
            Decimal(_sum_mod(_ROW_COUNT, 97) + _sum_mod(_ROW_COUNT, 31)),
        )
        plan, elapsed = await _best_plan(tables.engine, sql)
        _assert_bounded_plan(plan, elapsed, expected_rows=_ROW_COUNT)


async def test_pocket_text_joins_unlogged_uuid_key_with_explicit_cast_and_bounded_plan():
    async with _tables("pocket") as tables:
        sql = (
            f"SELECT COUNT(*), SUM(w.operand_value + p.pocket_value) "
            f"FROM {tables.operational} w JOIN {tables.pocket} p "
            "ON w.entity_key = CAST(p.entity_key AS UUID)"
        )
        assert await _exact_result(tables.engine, sql) == (
            _ROW_COUNT,
            Decimal(_sum_mod(_ROW_COUNT, 89) + _sum_mod(_ROW_COUNT, 43)),
        )
        plan, elapsed = await _best_plan(tables.engine, sql)
        _assert_bounded_plan(plan, elapsed, expected_rows=_ROW_COUNT)


async def test_three_way_aggregate_pocket_operational_join_keeps_sparse_exactness():
    async with _tables("three_way") as tables:
        sql = (
            f"SELECT COUNT(*), SUM(w.operand_value + a.aggregate_value + p.pocket_value) "
            f"FROM {tables.operational} w JOIN {tables.aggregate} a "
            "ON w.region_key = a.region_key "
            f"JOIN {tables.pocket} p ON w.region_key = p.region_key"
        )
        matching = range(6, _ROW_COUNT + 1, 6)
        expected_sum = sum(g % 73 + g % 37 + g % 19 for g in matching)
        expected_rows = _ROW_COUNT // 6
        assert await _exact_result(tables.engine, sql) == (
            expected_rows,
            Decimal(expected_sum),
        )
        plan, elapsed = await _best_plan(tables.engine, sql)
        _assert_bounded_plan(
            plan,
            elapsed,
            expected_rows=expected_rows,
            minimum_join_count=2,
        )


async def test_concurrent_aggregate_workarea_readers_overlap_with_exact_answers():
    """P3-C7: concurrent readers hold their exact answers at the same moment."""
    async with _tables("aggregate") as tables:
        sql = (
            f"SELECT COUNT(*), SUM(w.operand_value + a.aggregate_value) "
            f"FROM {tables.operational} w JOIN {tables.aggregate} a "
            "ON w.region_key = a.region_key"
        )
        expected = (
            _ROW_COUNT,
            Decimal(_sum_mod(_ROW_COUNT, 97) + _sum_mod(_ROW_COUNT, 31)),
        )
        # Every reader keeps its transaction open until all have an answer. A
        # reader that waits for another one never gets there, on any host.
        all_answered = asyncio.Barrier(_CONCURRENCY)

        async def read_once() -> tuple[int, Decimal]:
            async with tables.engine.connect() as connection:
                async with connection.begin():
                    await connection.execute(
                        text(f"SET LOCAL statement_timeout = {_MAX_MS}")
                    )
                    row = (await connection.execute(text(sql))).one()
                    await all_answered.wait()
            return int(row[0]), Decimal(row[1])

        async with asyncio.timeout(_MAX_MS * max(2, _CONCURRENCY) / 1_000):
            async with asyncio.TaskGroup() as group:
                readers = [group.create_task(read_once()) for _ in range(_CONCURRENCY)]
        assert [reader.result() for reader in readers] == [expected] * _CONCURRENCY


async def test_null_alignment_keys_preserve_exact_counts_under_is_not_distinct():
    """P3-C7: NULL keys stay exact under IS NOT DISTINCT FROM (compose equality)."""
    suffix = uuid.uuid4().hex
    schema = f"join_perf_{suffix[:12]}"
    quoted_schema = quote_table_ref("postgresql", schema)
    left = quote_table_ref("postgresql", f"workarea.null_left_{suffix}")
    right = quote_table_ref("postgresql", f"{schema}.null_right_{suffix[:12]}")
    engine = create_async_engine(_DATABASE_URL, future=True)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f"CREATE SCHEMA {quoted_schema}"))
            await connection.execute(
                text(
                    f"CREATE UNLOGGED TABLE {left} "
                    "(region_key INTEGER, operand_value NUMERIC NOT NULL)"
                )
            )
            await connection.execute(
                text(
                    f"CREATE TABLE {right} "
                    "(region_key INTEGER, aggregate_value NUMERIC NOT NULL)"
                )
            )
            await connection.execute(
                text(
                    f"INSERT INTO {left} (region_key, operand_value) VALUES "
                    "(1, 10), (NULL, 1), (2, 20)"
                )
            )
            await connection.execute(
                text(
                    f"INSERT INTO {right} (region_key, aggregate_value) VALUES "
                    "(1, 100), (NULL, 2), (2, 200)"
                )
            )
            await connection.execute(text(f"ANALYZE {left}"))
            await connection.execute(text(f"ANALYZE {right}"))
        sql_eq = (
            f"SELECT COUNT(*) FROM {left} w JOIN {right} a "
            "ON w.region_key = a.region_key"
        )
        sql_indistinct = (
            f"SELECT COUNT(*) FROM {left} w JOIN {right} a "
            "ON w.region_key IS NOT DISTINCT FROM a.region_key"
        )
        async with engine.connect() as connection:
            eq_count = int((await connection.execute(text(sql_eq))).scalar_one())
            indistinct_count = int(
                (await connection.execute(text(sql_indistinct))).scalar_one()
            )
        assert eq_count == 2  # NULL=NULL dropped by =
        assert indistinct_count == 3  # NULL matched via IS NOT DISTINCT FROM
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE"))
            await connection.execute(text(f"DROP TABLE IF EXISTS {left}"))
        await engine.dispose()


async def test_row_aligned_null_safe_key_match_equals_is_not_distinct_and_hashes():
    """Bug-10467: the combine's NULL-matching key join keeps IS NOT DISTINCT
    FROM semantics exactly (NULL keys match, NULL never matches a value, the
    type's own equality decides) and is an equi-join the planner can hash or
    merge instead of nested-looping.

    Test escape: only the IS NOT DISTINCT FROM semantics were pinned, never the
    plan shape it forces. Tier: T1."""
    from src.composition.row_aligned_runtime import null_safe_key_match

    suffix = uuid.uuid4().hex[:12]
    schema = f"null_safe_{suffix}"
    quoted_schema = quote_table_ref("postgresql", schema)
    left = quote_table_ref("postgresql", f"{schema}.left_keys")
    right = quote_table_ref("postgresql", f"{schema}.right_keys")
    engine = create_async_engine(_DATABASE_URL, future=True)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f"CREATE SCHEMA {quoted_schema}"))
            for table in (left, right):
                await connection.execute(
                    text(f"CREATE TABLE {table} (k_int INTEGER, k_text TEXT, k_num NUMERIC)")
                )
            await connection.execute(text(
                f"INSERT INTO {left} VALUES (1, 'a', 1.0), (NULL, 'a', 2), "
                "(2, NULL, NULL), (NULL, NULL, NULL), (3, 'b', 3)"
            ))
            await connection.execute(text(
                f"INSERT INTO {right} VALUES (1, 'a', 1.00), (NULL, 'a', 2), "
                "(2, NULL, NULL), (NULL, NULL, NULL), (3, 'B', 3), (NULL, 'b', 3)"
            ))
        keys = ("k_int", "k_text", "k_num")
        indistinct = " AND ".join(f"l.{k} IS NOT DISTINCT FROM r.{k}" for k in keys)
        rewritten = " AND ".join(null_safe_key_match(f"l.{k}", f"r.{k}") for k in keys)

        def pairs(condition):
            return (
                f"SELECT l.k_int, l.k_text, l.k_num, r.k_int, r.k_text, r.k_num "
                f"FROM {left} l JOIN {right} r ON {condition} ORDER BY 1, 2, 3"
            )

        async with engine.connect() as connection:
            expected = [tuple(row) for row in (await connection.execute(text(pairs(indistinct)))).all()]
            actual = [tuple(row) for row in (await connection.execute(text(pairs(rewritten)))).all()]
            assert expected == actual
            # (1,'a',1.0)~(1,'a',1.00), both NULL-bearing tuples, no case-folded
            # or NULL-vs-value match.
            assert len(actual) == 4
            await connection.execute(text("SET LOCAL enable_nestloop = off"))
            plan = "\n".join(
                row[0] for row in (
                    await connection.execute(text(f"EXPLAIN {pairs(rewritten)}"))
                ).all()
            )
            assert "Hash Join" in plan or "Merge Join" in plan, plan
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE"))
        await engine.dispose()
