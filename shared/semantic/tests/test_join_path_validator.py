"""Revival plan Lane 3a: the deploy-time proof that two paths give the same rows."""

import asyncio

import pytest
import sqlglot

import shared.source_executor as source_executor
from shared.semantic.fact_group_assistant import analyse_fact_groups, blocking_items
from shared.semantic.fact_group_assistant import PathPair
from shared.semantic.join_path_validator import (
    REASON_NO_ROW_IDENTITY,
    build_path_preview_sql,
    build_path_proof_sql,
    path_graph_from_snapshot,
    prove_path_pairs,
    unmeasured_pair_keys,
)

SNAPSHOT = {
    "tables": [
        {"id": "f", "table_type": "fact", "physical_name": "sales.f_sales"},
        {"id": "s", "table_type": "dimension", "physical_name": "sales.d_store"},
        {"id": "r", "table_type": "dimension", "physical_name": "sales.d_region"},
    ],
    "columns": [
        {"id": "f_id", "model_table_id": "f", "column_name": "sale_id", "is_primary_key": True},
        {"id": "f_region", "model_table_id": "f", "column_name": "region_id"},
        {"id": "f_store", "model_table_id": "f", "column_name": "store_id"},
        {"id": "f_amount", "model_table_id": "f", "column_name": "amount"},
        {"id": "s_id", "model_table_id": "s", "column_name": "store_id", "is_primary_key": True},
        {"id": "s_region", "model_table_id": "s", "column_name": "region_id"},
        {"id": "r_id", "model_table_id": "r", "column_name": "region_id", "is_primary_key": True},
    ],
    "joins": [
        {"id": "j1", "left_table_id": "f", "right_table_id": "r", "left_column_id": "f_region", "right_column_id": "r_id"},
        {"id": "j2", "left_table_id": "f", "right_table_id": "s", "left_column_id": "f_store", "right_column_id": "s_id"},
        {"id": "j3", "left_table_id": "s", "right_table_id": "r", "left_column_id": "s_region", "right_column_id": "r_id"},
    ],
    "measures": [{"id": "m", "default_agg": "SUM", "source_column_id": "f_amount"}],
    "fact_groups": [{"id": "g", "table_bindings": [{"model_table_id": t} for t in ("f", "s", "r")]}],
}


def _items():
    return analyse_fact_groups(SNAPSHOT["tables"], SNAPSHOT["joins"], SNAPSHOT["fact_groups"])


def _region_pair(items):
    [item] = [i for i in items if i.kind == "several_paths"]
    return item, {p.target_table_id: p for p in item.path_pairs}["r"]


def test_proof_sql_walks_both_paths_from_the_fact_and_compares_per_region():
    item, pair = _region_pair(_items())
    graph = path_graph_from_snapshot(SNAPSHOT)
    sql = build_path_proof_sql(connector="postgresql", graph=graph, pair=pair)
    sqlglot.parse_one(sql, read="postgres")
    planned, alternative = sql.split('"p2" AS')
    assert '"sales"."f_sales" "t0" LEFT JOIN "sales"."d_region" "t1" ON "t0"."region_id" = "t1"."region_id"' in planned
    assert ('LEFT JOIN "sales"."d_store" "t1" ON "t0"."store_id" = "t1"."store_id" '
            'LEFT JOIN "sales"."d_region" "t2" ON "t1"."region_id" = "t2"."region_id"') in alternative
    # Rows are compared by the fact's key, not by per-region totals (F01).
    assert '"t0"."sale_id" AS "a0"' in planned and '"t0"."sale_id" AS "a0"' in alternative
    assert 'ROUND(SUM("s"), 6)' in sql
    assert '"t2"."region_id" AS "k0"' in alternative


def test_proof_sql_transpiles_for_bigquery():
    _item, pair = _region_pair(_items())
    sql = build_path_proof_sql(connector="bigquery", graph=path_graph_from_snapshot(SNAPSHOT), pair=pair)
    assert "`sales`.`f_sales`" in sql
    sqlglot.parse_one(sql, read="bigquery")


def test_proof_and_preview_sql_render_once_across_dialects(caplog):
    _item, pair = _region_pair(_items())
    bq_snapshot = {
        **SNAPSHOT,
        "columns": [
            {**c, "column_name": "region`id"} if c["column_name"] == "region_id" else c
            for c in SNAPSHOT["columns"]
        ],
    }
    with caplog.at_level("WARNING"):
        bq_proof = build_path_proof_sql(
            connector="bigquery", graph=path_graph_from_snapshot(bq_snapshot), pair=pair,
        )
        tsql_preview = build_path_preview_sql(
            connector="sqlserver", graph=path_graph_from_snapshot(SNAPSHOT), pair=pair, limit=20,
        )
        redshift_preview = build_path_preview_sql(
            connector="redshift", graph=path_graph_from_snapshot(SNAPSHOT), pair=pair, limit=20,
        )
    assert "could not be translated" not in caplog.text
    sqlglot.parse_one(bq_proof, read="bigquery")
    sqlglot.parse_one(tsql_preview, read="tsql")
    sqlglot.parse_one(redshift_preview, read="redshift")
    assert "TOP 20" in tsql_preview and "LIMIT" not in tsql_preview
    assert redshift_preview.endswith("LIMIT 20")


def test_measurement_reports_both_equivalent_and_differing_paths(monkeypatch):
    items = _items()
    graph = path_graph_from_snapshot(SNAPSHOT)
    results = iter([0, 3])

    captured_kwargs = []

    async def fake_execute(conn, sql, **kwargs):
        captured_kwargs.append(kwargs)
        return [{"N_DIFFERING": next(results), "n_rows_planned": 10, "n_rows_alternative": 10}], []

    monkeypatch.setattr(source_executor, "execute_source_sql", fake_execute)
    verdicts = asyncio.run(prove_path_pairs(items=items, graph=graph, conn_obj=object(), connector="postgresql"))
    assert [v.equivalent for v in verdicts] == [True, False]
    assert blocking_items(items) == []
    assert captured_kwargs and all(
        kw.get("read_only") is True and kw.get("max_rows") == 1 for kw in captured_kwargs
    )


def test_unmeasured_paths_remain_visible_without_blocking():
    items = _items()
    assert blocking_items(items) == []
    verdicts = asyncio.run(prove_path_pairs(
        items=items, graph=path_graph_from_snapshot(SNAPSHOT), conn_obj=None, connector="postgresql",
    ))
    assert {v.measured for v in verdicts} == {False}
    assert unmeasured_pair_keys(verdicts) == {pair.key for item in items for pair in item.path_pairs}


def test_preview_sql_lists_only_disagreeing_regions_bounded():
    _item, pair = _region_pair(_items())
    sql = build_path_preview_sql(connector="postgresql", graph=path_graph_from_snapshot(SNAPSHOT), pair=pair, limit=20)
    sqlglot.parse_one(sql, read="postgres")
    assert sql.endswith("LIMIT 20")
    assert "HAVING" in sql and '"rows_planned"' in sql and '"total_alternative"' in sql


# T20-DEEP-AUDIT F01: two paths that swap fact rows between regions keep every
# per-region count and total, but they are not the same rows.
SWAP = {
    "tables": [
        {"id": "f", "physical_name": "fact"},
        {"id": "r", "physical_name": "region"},
    ],
    "columns": [
        {"id": "f_id", "model_table_id": "f", "column_name": "id", "is_primary_key": True},
        {"id": "f_direct", "model_table_id": "f", "column_name": "direct_region"},
        {"id": "f_other", "model_table_id": "f", "column_name": "other_region"},
        {"id": "f_amount", "model_table_id": "f", "column_name": "amount"},
        {"id": "r_id", "model_table_id": "r", "column_name": "region_id", "is_primary_key": True},
    ],
    "joins": [
        {"id": "j1", "left_table_id": "f", "right_table_id": "r", "left_column_id": "f_direct", "right_column_id": "r_id"},
        {"id": "j2", "left_table_id": "f", "right_table_id": "r", "left_column_id": "f_other", "right_column_id": "r_id"},
    ],
    "measures": [{"id": "m", "default_agg": "SUM", "source_column_id": "f_amount"}],
}
SWAP_PAIR = PathPair(anchor_table_id="f", target_table_id="r", planned=("j1",), alternative=("j2",))


def _differing(rows, snapshot=SWAP, extra_column="unused"):
    import sqlite3

    db = sqlite3.connect(":memory:")
    db.executescript(
        "CREATE TABLE fact (id INTEGER PRIMARY KEY, direct_region TEXT, other_region TEXT, amount INTEGER, "
        + sqlglot.exp.to_identifier(extra_column, quoted=True).sql() + " TEXT);"
        "CREATE TABLE region (region_id TEXT PRIMARY KEY); INSERT INTO region VALUES ('A'), ('B');"
    )
    db.executemany("INSERT INTO fact VALUES (?, ?, ?, ?, ?)", [(*row, None)[:5] for row in rows])
    sql = build_path_proof_sql(connector="postgresql", graph=path_graph_from_snapshot(snapshot), pair=SWAP_PAIR)
    return db.execute(sql).fetchone()


def test_swapped_membership_with_equal_counts_and_totals_is_not_equivalent():
    n_differing, members_1, members_2, rows_1, rows_2, total_1, total_2 = _differing(
        [(1, "A", "B", 100), (2, "B", "A", 100)])
    assert (rows_1, rows_2, total_1, total_2) == (2, 2, 200, 200)
    assert n_differing > 0


def test_same_membership_through_both_paths_is_equivalent():
    assert _differing([(1, "A", "A", 100), (2, "B", "B", 50), (3, None, None, 7)])[0] == 0


@pytest.mark.parametrize("stored", ["[other_region]", '"other_region"'])
def test_a_key_name_with_delimiters_is_read_as_registered(stored):
    """The stored name is one identifier; the plain column beside it holds other values."""
    snapshot = {**SWAP, "columns": [
        {**c, "column_name": stored} if c["id"] == "f_other" else c for c in SWAP["columns"]]}
    assert _differing([(1, "A", "B", 100, "A"), (2, "B", "A", 100, "B")], snapshot, stored)[0] == 0


def test_a_fact_without_a_declared_key_is_unproved_not_equivalent(monkeypatch):
    snapshot = {**SWAP, "columns": [c for c in SWAP["columns"] if c["id"] != "f_id"]}
    item = type("Item", (), {"kind": "several_paths", "path_pairs": [SWAP_PAIR], "key": "k", "group_id": None})()

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("no proof query without a fact key")

    monkeypatch.setattr(source_executor, "execute_source_sql", fail_if_called)
    [verdict] = asyncio.run(prove_path_pairs(
        items=[item], graph=path_graph_from_snapshot(snapshot), conn_obj=object(), connector="postgresql"))
    assert verdict.equivalent is None and verdict.reason == REASON_NO_ROW_IDENTITY
