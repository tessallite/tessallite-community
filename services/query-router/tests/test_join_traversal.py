"""Source rendering follows the shared deterministic join planner.

The diamond fixture distinguishes required-before-intermediate planning from
the retired physical aggregate BFS renderer. Current aggregate creation and
refresh consume the governed source compile, so the relevant guards are the
source renderer's selected tables/order and the planner's input-order
independence. The compiler identity guard lives in
shared/semantic/tests/test_bug8637_aggregate_model_query.py.
"""
from __future__ import annotations

import sqlite3

from sqlglot import exp, parse_one
from types import SimpleNamespace as NS

import pytest

from shared.semantic.join_planner import AmbiguousJoinPath, plan_join_tree
from src.ir.logical_query import SemanticBindingError
from src.rewrite.joins import _build_joined_from_clause


def _graph(table_names, edges):
    tables = {
        t: NS(id=t, physical_name=f"sch.{t}", alias=t) for t in table_names
    }
    columns: dict[str, NS] = {}
    joins = []

    for jid, (lt, rt, join_type) in enumerate(edges):
        lc, rc = f"c_{lt}_{jid}", f"c_{rt}_{jid}"
        columns[lc] = NS(id=lc, model_table_id=lt, column_name=f"{lt}_key")
        columns[rc] = NS(id=rc, model_table_id=rt, column_name=f"{rt}_key")
        joins.append(NS(
            id=str(jid), left_table_id=lt, right_table_id=rt,
            left_column_id=lc, right_column_id=rc, join_type=join_type,
        ))

    return tables, columns, joins


def _diamond():
    return _graph("ABCD", [
        ("A", "B", "inner"), ("A", "C", "inner"),
        ("B", "D", "inner"), ("C", "D", "inner"),
    ])


def _live_tables(tables, columns, joins, anchor, required, preferred=None):
    from_sql = _build_joined_from_clause(
        base_table_id=anchor,
        required_table_ids=set(required),
        joins=joins,
        tables_by_id=tables,
        columns_by_id=columns,
        alias_by_table_id={anchor: "t0"},
        preferred_join_ids=preferred,
    )
    assert from_sql is not None, "the live builder could not span the graph"
    statement = parse_one(f"SELECT * FROM {from_sql}", read="postgres")
    relations = [table.name for table in statement.find_all(exp.Table)]
    return relations, from_sql


def _aggregate_tables(joins, anchor, required, preferred=None):
    """What the aggregate CTAS joins: the shared plan's tables (in order)."""
    plan = plan_join_tree(anchor, set(required), joins, table_ids={"A", "B", "C", "D"},
                          preferred_join_ids=preferred)
    assert plan is not None
    return [anchor] + [step.to_table_id for step in plan]


# The diamond reaches D through B or through C. Without a saved path both
# builders refuse it and name both paths (constitution 7.2); with the saved
# path A-C, C-D both select the same tables.
_SAVED_PATH = ["1", "3"]


def test_source_render_follows_the_shared_join_plan():
    """The guard: same model, same question, same FROM on both routes."""
    tables, columns, joins = _diamond()
    with pytest.raises(SemanticBindingError, match="Two join paths can answer this query"):
        _live_tables(tables, columns, joins, "A", {"C", "D"})
    with pytest.raises(AmbiguousJoinPath):
        _aggregate_tables(joins, "A", {"C", "D"})

    live, _ = _live_tables(tables, columns, joins, "A", {"C", "D"}, _SAVED_PATH)
    agg = _aggregate_tables(joins, "A", {"C", "D"}, _SAVED_PATH)
    # The saved path never drags in the unrequired intermediate B, and the
    # source SQL joins in the planned order.
    assert live == agg == ["A", "C", "D"]


def test_input_order_does_not_change_the_join_plan_or_render():
    """Input order no longer matters anywhere: the planner canonicalises
    internally and walks the joined set in insertion order."""
    tables, columns, joins = _diamond()
    refusals = set()
    for ordered in (joins, list(reversed(joins))):
        with pytest.raises(SemanticBindingError) as refused:
            _live_tables(tables, columns, ordered, "A", {"C", "D"})
        refusals.add(str(refused.value))
    assert len(refusals) == 1
    forward = _aggregate_tables(joins, "A", {"C", "D"}, _SAVED_PATH)
    backward = _aggregate_tables(list(reversed(joins)), "A", {"C", "D"}, _SAVED_PATH)
    assert forward == backward
    live_fwd, _ = _live_tables(tables, columns, joins, "A", {"C", "D"}, _SAVED_PATH)
    live_bwd, _ = _live_tables(tables, columns, list(reversed(joins)), "A", {"C", "D"}, _SAVED_PATH)
    assert live_fwd == live_bwd == forward


def test_plan_skips_an_earlier_branch_that_cannot_reach_the_required_table():
    tables, _, joins = _diamond()
    joins = [joins[0], joins[1], joins[3]]  # A-B, A-C, C-D
    plan = plan_join_tree("A", {"D"}, joins, table_ids=set(tables))
    assert [s.to_table_id for s in plan] == ["C", "D"]
    assert plan_join_tree("A", {"D"}, joins, table_ids={"A", "B", "D"}) is None


def test_required_paths_preserve_mixed_join_population():
    tables, columns, joins = _graph("ABCDEF", [
        ("A", "B", "right"), ("A", "C", "inner"), ("B", "D", "inner"),
        ("D", "E", "inner"), ("C", "F", "inner"),
    ])
    _, from_sql = _live_tables(tables, columns, joins, "A", {"E", "F"})
    with sqlite3.connect(":memory:") as source:
        source.executescript("""
            ATTACH DATABASE ':memory:' AS sch;
            CREATE TABLE sch.A (A_key INTEGER);
            CREATE TABLE sch.B (B_key INTEGER);
            CREATE TABLE sch.C (C_key INTEGER);
            CREATE TABLE sch.D (D_key INTEGER);
            CREATE TABLE sch.E (E_key INTEGER);
            CREATE TABLE sch.F (F_key INTEGER);
            INSERT INTO sch.A VALUES (1);
            INSERT INTO sch.B VALUES (1), (2);
            INSERT INTO sch.C VALUES (1);
            INSERT INTO sch.D VALUES (1), (2);
            INSERT INTO sch.E VALUES (1), (2);
            INSERT INTO sch.F VALUES (1);
        """)
        # The inner branch removes the orphan kept by the RIGHT join.
        assert source.execute(f"SELECT E.E_key, F.F_key FROM {from_sql}").fetchall() == [(1, 1)]
