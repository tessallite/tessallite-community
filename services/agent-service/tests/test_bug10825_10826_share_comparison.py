"""Planner-authored shares, comparisons and grouped-window expression contracts.

Population clauses and requested outputs retain their declared meaning.
Conditional member baselines retain complete expressions and NULL semantics;
grouped-window repairs preserve the window and never infer average weights.
"""
from __future__ import annotations

import json
import os
import types
import sqlite3

import pytest

from src.planning.validation import (
    apply_pre_validation_repairs,
    ensure_member_amount_projections,
    fix_windowed_total_over_groups,
)
from src.tools.expressions import (
    FuncCall,
    normalize_dimension,
    normalize_filter,
    normalize_node,
    normalize_projection,
    render,
)
from src.tools.spec import QueryToolCall, parse_tool_call
from src.exec.query import build_sql



def _bundle():
    return types.SimpleNamespace(model_profiles=[types.SimpleNamespace(
        id="m1", measure_names=["budget_amount"],
        dimension_names=["region", "period", "unit_price"],
    )])


_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ.get(
    "TESSALLITE_IMPORTER_REHYDRATION_DB_URL"
)


@pytest.fixture
async def postgres_rows():
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(_DB_URL)
    try:
        async with engine.connect() as db:
            await db.execute(text("CREATE TEMP TABLE sample (region TEXT, budget_amount INTEGER, unit_price INTEGER)"))
            await db.execute(text("INSERT INTO sample VALUES ('EMEA', 10, 10), ('EMEA', 10, 10), ('NA', 20, 20)"))
            yield db
    finally:
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.skipif(not _DB_URL, reason="no integration DB URL configured")
@pytest.mark.parametrize("aliased", [False, True])
async def test_grouped_numeric_window_preserves_distinct_key_total(postgres_rows, aliased):
    """Bug-11177: duplicate source keys must not change a group-key total."""
    from sqlalchemy import text

    dimension = {"expr": {"field": "unit_price"}, "alias": "price"} if aliased else "unit_price"
    call = parse_tool_call(json.dumps({"query": {
        "model_id": "m1", "measures": [], "dimensions": [dimension],
        "projections": [{"expr": {"fn": "sum", "args": [{"field": "unit_price"}], "over": {}},
                         "alias": "total"}],
        "sort": [{"name": "price" if aliased else "unit_price", "direction": "asc"}],
    }}))
    original = list(call.projection_refs)
    apply_pre_validation_repairs(call, _bundle())
    assert (await postgres_rows.execute(text(build_sql("sample", call)))).all() == [(10, 30), (20, 30)]
    assert call.projection_refs == original
    _assert_projection_replay(call)


@pytest.mark.integration
@pytest.mark.skipif(not _DB_URL, reason="no integration DB URL configured")
@pytest.mark.parametrize("wrapper", ["plain", "sort", "outer", "result_filter"])
async def test_conditional_fact_preserves_requested_breakdown_and_references(postgres_rows, wrapper):
    """Bug-11178/Bug-11179: selected group outputs remain available to every wrapper."""
    from sqlalchemy import text

    body = {"model_id": "m1", "measures": ["budget_amount"], "dimensions": ["region"],
            "projections": [{"expr": _member_aggregate("sum", "budget_amount", "EMEA", 0), "alias": "emea"}]}
    if wrapper == "sort":
        body["sort"] = [{"name": "region", "direction": "asc"}]
    elif wrapper == "outer":
        body["outer"] = {"dimensions": ["region"], "projections": [
            {"expr": {"fn": "sum", "args": [{"field": "budget_amount"}]}, "alias": "total"}]}
    elif wrapper == "result_filter":
        body["result_filter"] = [{"name": "region", "op": "eq", "value": "EMEA"}]
    call = parse_tool_call(json.dumps({"query": body}))
    original_refs = list(call.dimension_refs)
    apply_pre_validation_repairs(call, _bundle())
    rows = sorted((await postgres_rows.execute(text(build_sql("sample", call)))).all())
    expected = [("EMEA", 20, 20), ("NA", 20, 0)]
    if wrapper == "outer":
        expected = [("EMEA", 20), ("NA", 20)]
    elif wrapper == "result_filter":
        expected = [("EMEA", 20, 20)]
    assert rows == expected
    assert call.dimensions == ["region"]
    assert call.dimension_refs == original_refs
    _assert_projection_replay(call)


@pytest.mark.parametrize("metadata", [None, types.SimpleNamespace(model_profiles=[])])
def test_ambiguous_window_input_is_left_for_router_correction(metadata):
    call = QueryToolCall(model_id="m1", measures=[], dimensions=["region"],
                         where=[], having=[], sort=[], projection_refs=[
                             _proj({"fn": "sum", "args": [{"field": "budget_amount"}], "over": {}}, "total")])
    original = list(call.projection_refs)
    assert not fix_windowed_total_over_groups(call, metadata)
    assert call.projection_refs == original

def _proj(expr, alias):
    return normalize_projection({"expr": expr, "alias": alias}, taken=set())


def _execute_synthetic(sql, rows):
    """Independent SQL semantics check over disposable, non-product rows."""
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE sample (region TEXT, period TEXT, budget_amount INTEGER)")
        db.executemany("INSERT INTO sample VALUES (?, ?, ?)", rows)
        return db.execute(sql).fetchall()


def _member_aggregate(fn, measure, member, otherwise=None):
    case = {"case": [{"when": {"op": "eq", "left": {"field": "region"},
                              "right": {"literal": member}},
                      "then": {"field": measure}}]}
    if otherwise != "omitted":
        case["else"] = {"literal": otherwise}
    return {"fn": fn, "args": [case]}


def _assert_projection_replay(call):
    from src.pipeline import _plan_dict
    from src.tools.spec import parse_tool_call

    replay = parse_tool_call(json.dumps(_plan_dict(call)))
    assert replay.projection_refs == call.projection_refs


def _share_comparison_projections():
    a = _member_aggregate("sum", "budget_amount", "EMEA", 0)
    b = _member_aggregate("sum", "budget_amount", "NA", 0)
    total = {"fn": "sum", "args": [{"field": "budget_amount"}]}
    difference = {"arith": "sub", "left": a, "right": b}

    def percent(numerator, denominator):
        return {"fn": "round", "args": [{"arith": "mul", "left": {
            "arith": "div", "left": numerator, "right": denominator},
            "right": {"literal": 100}}, {"literal": 2}]}

    return [_proj(expr, alias) for expr, alias in [
        (a, "emea_budget_amount"), (b, "na_budget_amount"),
        (percent(a, total), "emea_share_pct"), (percent(b, total), "na_share_pct"),
        (percent(difference, total), "share_gap_pp"),
        (percent(difference, {"fn": "nullif", "args": [b, {"literal": 0}]}),
         "relative_pct_vs_baseline_share"), (total, "total_budget_amount"),
    ]]


def test_pre_validation_preserves_requested_share_outputs_and_ordering():
    share = _proj({"fn": "ratio_to_total", "args": [
        {"fn": "sum", "args": [{"field": "budget_amount"}]}]}, "part_ratio")
    original = [share, _proj({"fn": "count", "args": [{"field": "budget_amount"}]}, "row_count")]
    filters = [{"name": "region", "op": "in", "value": ["EMEA", "NA"]}]
    ordering = [{"name": "period", "direction": "asc"}]
    call = QueryToolCall(
        model_id="m1", measures=["budget_amount", "order_count"],
        dimensions=["region", "period"], projection_refs=list(original),
        where=[], having=[], sort=list(ordering), result_filter=list(filters),
    )
    dimension_refs = list(call.dimension_refs)

    apply_pre_validation_repairs(call)

    assert call.projection_refs == original
    assert call.measures == ["budget_amount", "order_count"]
    assert call.dimensions == ["region", "period"]
    assert call.dimension_refs == dimension_refs
    assert call.result_filter == filters
    assert call.sort == ordering
    _assert_projection_replay(call)


@pytest.mark.parametrize("population,structured,expected", [
    ("inclusive", False, {"EMEA": .6, "NA": .4}),
    ("inclusive", True, {"EMEA": .6, "NA": .4}),
    ("single", False, {"EMEA": 1}),
    ("single", True, {"EMEA": 1}),
    ("display", False, {"EMEA": .3, "NA": .2}),
    ("exclusive", False, {"NA": 2 / 7, "APAC": 5 / 7}),
    ("exclusive", True, {"NA": 2 / 7, "APAC": 5 / 7}),
])
def test_share_population_clauses_preserve_values(population, structured, expected):
    amount = {"fn": "sum", "args": [{"field": "budget_amount"}]}
    if population in {"inclusive", "display"}:
        predicate = {"name": "region", "op": "in", "value": ["EMEA", "NA"]}
        right = [{"literal": member} for member in predicate["value"]]
    else:
        predicate = {"name": "region", "op": "eq" if population == "single" else "neq",
                     "value": "EMEA"}
        right = {"literal": "EMEA"}
    where = [predicate] if population != "display" and not structured else []
    typed = [normalize_filter({"op": predicate["op"], "left": {"field": "region"},
                               "right": right}, clause="where")] if structured else []
    displayed = [predicate] if population == "display" else []
    original = [_proj({"fn": "ratio_to_total", "args": [amount]}, "part_ratio"),
                _proj({"fn": "sum", "args": [amount], "over": {}}, "population")]
    call = QueryToolCall(
        model_id="m1", measures=["budget_amount"], dimensions=["region"],
        projection_refs=list(original), where=list(where), where_refs=list(typed),
        result_filter=list(displayed), having=[], sort=[],
    )

    apply_pre_validation_repairs(call)

    assert call.where == where
    assert call.where_refs == typed
    assert call.result_filter == displayed
    assert call.projection_refs == original
    rows = _execute_synthetic(build_sql("sample", call), [
        ("EMEA", "2026", 30), ("NA", "2026", 20), ("APAC", "2026", 50),
    ])
    assert {row[0]: row[2] for row in rows} == pytest.approx(expected)
    assert {row[3] for row in rows} == ({100} if population == "display"
                                      else {sum(row[1] for row in rows)})


@pytest.mark.parametrize("fn", ["sum", "avg", "min", "max"])
@pytest.mark.parametrize("otherwise", [0, None, "omitted"])
def test_member_baselines_preserve_aggregate_and_null_semantics(fn, otherwise):
    emea = _member_aggregate(fn, "budget_amount", "EMEA", otherwise)
    na = _member_aggregate(fn, "budget_amount", "NA", otherwise)
    difference = _proj({"arith": "sub", "left": emea, "right": na}, "difference")
    call = QueryToolCall(
        model_id="m1", measures=[], dimensions=[], where=[], having=[], sort=[],
        projection_refs=[difference],
    )
    assert apply_pre_validation_repairs(call)
    assert difference in call.projection_refs
    baselines = {proj.alias: proj for proj in call.projection_refs if proj != difference}
    assert baselines["emea_budget_amount"].node == difference.node.left
    assert baselines["na_budget_amount"].node == difference.node.right
    _assert_projection_replay(call)
    assert not apply_pre_validation_repairs(call)

    else_sql = "" if otherwise == "omitted" else f" ELSE {'NULL' if otherwise is None else otherwise}"
    reference = f"SELECT {fn}(CASE WHEN region = 'EMEA' THEN budget_amount{else_sql} END) FROM sample"
    for values in [
        [("EMEA", "2026", 10), ("EMEA", "2026", 30), ("NA", "2026", 100)],
        [("NA", "2026", 100)],
        [("EMEA", "2026", None), ("NA", "2026", 100)],
        [],
    ]:
        baseline_sql = f"SELECT {render(baselines['emea_budget_amount'].node)} FROM sample"
        assert _execute_synthetic(baseline_sql, values) == _execute_synthetic(reference, values)


@pytest.mark.integration
@pytest.mark.skipif(not _DB_URL, reason="no integration DB URL configured")
@pytest.mark.parametrize("fn", ["sum", "avg", "min", "max"])
@pytest.mark.parametrize("otherwise", [0, None, "omitted"])
async def test_literal_member_set_comparison_exposes_one_intact_amount(postgres_rows, fn, otherwise):
    """Bug-11214: a literal IN population has one executed supporting amount."""
    from sqlalchemy import text

    members = _member_aggregate(fn, "budget_amount", "UK", otherwise)
    members["args"][0]["case"][0]["when"] = {
        "op": "in", "left": {"field": "region"},
        "right": [{"literal": "UK"}, {"literal": "IE"}],
    }
    baseline = _member_aggregate(fn, "budget_amount", "NA", otherwise)
    call = parse_tool_call(json.dumps({"query": {
        "model_id": "m1", "measures": ["budget_amount"], "dimensions": ["unit_price"],
        "where": [{"name": "region", "op": "neq", "value": "APAC"}],
        "sort": [{"name": "unit_price", "direction": "asc"}],
        "projections": [{"expr": {"arith": "sub", "left": members, "right": baseline},
                         "alias": "difference"}],
    }}))
    original = call.projection_refs[0]
    original_fields = original.base_fields
    authored = (list(call.measures), list(call.dimension_refs), list(call.where), list(call.sort))

    assert apply_pre_validation_repairs(call, _bundle())
    member_outputs = [proj for proj in call.projection_refs if proj.node == original.node.left]
    assert len(member_outputs) == 1
    supporting = member_outputs[0]
    assert supporting.node is original.node.left
    assert supporting.node.args[0].arms[0].when is original.node.left.args[0].arms[0].when
    assert supporting.raw["expr"] is original.raw["expr"]["left"]
    assert supporting.base_fields == original_fields
    assert authored == (call.measures, call.dimension_refs, call.where, call.sort)
    assert original in call.projection_refs
    _assert_projection_replay(call)
    assert not apply_pre_validation_repairs(call, _bundle())

    # This connection owns only the fixture's temporary table.
    await postgres_rows.execute(text("DELETE FROM sample"))
    await postgres_rows.execute(text("INSERT INTO sample VALUES "
        "('UK',10,1),('IE',30,1),('NA',100,1),('APAC',500,1),"
        "('UK',5,2),('IE',NULL,2),('NA',20,2),('OTHER',NULL,3)"))
    result = await postgres_rows.execute(text(build_sql("sample", call)))
    actual = {row["unit_price"]: row for row in result.mappings().all()}
    else_sql = "" if otherwise == "omitted" else f" ELSE {'NULL' if otherwise is None else otherwise}"
    component_sql = f"{fn}(CASE WHEN region IN ('UK','IE') THEN budget_amount{else_sql} END)"
    comparison_sql = f"{fn}(CASE WHEN region = 'NA' THEN budget_amount{else_sql} END)"
    # Independent read-only oracle: no planner, repair, renderer or generated alias.
    expected = (await postgres_rows.execute(text(
        f"SELECT unit_price, SUM(budget_amount) AS total, {component_sql} AS component, "
        f"{comparison_sql} AS baseline, ({component_sql} - {comparison_sql}) AS difference "
        "FROM sample WHERE region <> 'APAC' GROUP BY unit_price ORDER BY unit_price"
    ))).mappings().all()
    other = next(proj.alias for proj in call.projection_refs if proj.node == original.node.right)
    assert list(actual) == [row["unit_price"] for row in expected]
    for row in expected:
        got = actual[row["unit_price"]]
        assert got["budget_amount"] == row["total"]
        assert got[supporting.alias] == row["component"]
        assert got[other] == row["baseline"]
        assert got["difference"] == row["difference"]


@pytest.mark.parametrize("members", [["UK", "IE"], ["é" * 50, "國" * 30]])
def test_member_set_aliases_are_bounded_collision_safe_and_replayable(members):
    """Bug-11214: a long set label and an existing output never corrupt evidence."""
    from shared.semantic.grain_resolver import bound_ident

    raw = _member_aggregate("sum", "budget_amount", "unused", None)
    raw["args"][0]["case"][0]["when"] = {
        "op": "in", "left": {"field": "region"},
        "right": [{"literal": member} for member in members],
    }
    alias = bound_ident("_".join(member.lower() for member in members) + "_budget_amount")
    original = [_proj({"literal": 123}, alias),
                _proj({"arith": "sub", "left": raw, "right": {"literal": 1}}, "difference")]
    call = QueryToolCall(model_id="m1", measures=[], dimensions=[], where=[], having=[], sort=[],
                         projection_refs=list(original))
    assert ensure_member_amount_projections(call)
    added = [proj for proj in call.projection_refs if proj not in original]
    assert len(added) == 1
    assert added[0].node is original[1].node.left
    assert added[0].alias != alias
    assert len(added[0].alias.encode("utf-8")) <= 63
    assert len({proj.alias for proj in call.projection_refs}) == len(call.projection_refs)
    _assert_projection_replay(call)
    assert not ensure_member_amount_projections(call)
    second = QueryToolCall(model_id="m1", measures=[], dimensions=[], where=[], having=[], sort=[],
                           projection_refs=list(original))
    assert ensure_member_amount_projections(second)
    assert second.projection_refs == call.projection_refs


@pytest.mark.parametrize("right", [
    [{"field": "other_region"}],
    [{"literal": "UK"}, {"field": "other_region"}],
    [{"arith": "add", "left": {"literal": 1}, "right": {"literal": 2}}],
])
def test_member_set_repair_does_not_guess_nonliteral_members(right):
    """Bug-11214: only a literal member population owns a supporting baseline."""
    raw = _member_aggregate("sum", "budget_amount", "unused", 0)
    raw["args"][0]["case"][0]["when"] = {
        "op": "in", "left": {"field": "region"}, "right": right,
    }
    original = _proj({"arith": "sub", "left": raw, "right": {"literal": 1}}, "difference")
    call = QueryToolCall(model_id="m1", measures=[], dimensions=[], where=[], having=[], sort=[],
                         projection_refs=[original])
    assert not ensure_member_amount_projections(call)
    assert call.projection_refs == [original]
    _assert_projection_replay(call)


def test_member_baselines_keep_distinct_expressions_and_unrelated_measures():
    budget_a = _member_aggregate("sum", "budget_amount", "EMEA", 0)
    budget_b = _member_aggregate("sum", "budget_amount", "NA", 0)
    units_a = _member_aggregate("avg", "units", "EMEA")
    units_b = _member_aggregate("avg", "units", "NA")
    average_a = _member_aggregate("avg", "budget_amount", "EMEA")
    null_a = _member_aggregate("sum", "budget_amount", "EMEA")
    authored = [
        _proj(budget_a, "existing_amount"),
        _proj({"arith": "sub", "left": budget_a, "right": budget_b}, "budget_difference"),
        _proj({"arith": "sub", "left": units_a, "right": units_b}, "units_difference"),
        _proj({"fn": "round", "args": [average_a, {"literal": 2}]}, "average_rounded"),
        _proj({"fn": "coalesce", "args": [null_a, {"literal": 0}]}, "known_amount"),
    ]
    sort = [{"name": "order_count", "direction": "desc"}]
    call = QueryToolCall(
        model_id="m1", measures=["order_count"], dimensions=["region"],
        projection_refs=list(authored), where=[], having=[], sort=list(sort),
    )

    assert apply_pre_validation_repairs(call)

    expected_nodes = [normalize_node(raw, clause="select") for raw in
                      (budget_a, budget_b, units_a, units_b, average_a, null_a)]
    for node in expected_nodes:
        assert sum(proj.node == node for proj in call.projection_refs) == 1
    assert all(proj in call.projection_refs for proj in authored)
    assert call.measures == ["order_count"]
    assert call.sort == sort
    _assert_projection_replay(call)
    assert not apply_pre_validation_repairs(call)

    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE sample (region TEXT, budget_amount INTEGER, units INTEGER, order_count INTEGER)")
        db.executemany("INSERT INTO sample VALUES (?, ?, ?, ?)", [
            ("EMEA", 10, 2, 1), ("EMEA", 30, 6, 4), ("NA", 100, 10, 9),
        ])
        cursor = db.execute(build_sql("sample", call))
        columns = [column[0] for column in cursor.description]
        values = {row[0]: dict(zip(columns, row)) for row in cursor.fetchall()}
    assert set(values) == {"EMEA", "NA"}
    for region, count, difference, baselines in [
        ("EMEA", 5, 40, (40, 0, 4, None, 20, 40)),
        ("NA", 9, -100, (0, 100, None, 10, None, None)),
    ]:
        assert values[region]["order_count"] == count
        assert values[region]["budget_difference"] == difference
        assert values[region]["units_difference"] is None
        for node, expected in zip(expected_nodes, baselines):
            alias = next(proj.alias for proj in call.projection_refs if proj.node == node)
            assert values[region][alias] == expected


def test_member_baseline_identity_includes_its_window():
    baseline = _member_aggregate("sum", "budget_amount", "EMEA")
    windowed = {**baseline, "over": {"partition_by": [{"field": "period"}]}}
    original = [_proj(baseline, "member_amount"), _proj({"arith": "add",
                "left": windowed, "right": {"literal": 1}}, "window_plus_one")]
    call = QueryToolCall(
        model_id="m1", measures=[], dimensions=[], projection_refs=list(original),
        where=[], having=[], sort=[],
    )
    assert ensure_member_amount_projections(call)
    expected = original[1].node.left
    added = next(proj for proj in call.projection_refs if proj not in original)
    assert added.node == expected
    assert added.node.over is expected.over
    assert len(call.projection_refs) == 3
    _assert_projection_replay(call)
    assert not ensure_member_amount_projections(call)


@pytest.mark.parametrize("window", [
    {"partition_by": [{"fn": "date_trunc", "args": [{"literal": "month"}, {"field": "business_date"}]}]},
    {"partition_by": [{"arith": "add", "left": {"field": "period_year"}, "right": {"literal": 1}}]},
    {"order_by": [{"expr": {"fn": "sum", "args": [{"field": "budget_amount"}]}, "direction": "desc"}]},
    {"order_by": [{"expr": {"fn": "coalesce", "args": [{"field": "business_date"},
         {"literal": "2026-01-01", "type": "timestamp"}]}, "direction": "asc"}]},
    {"partition_by": [{"field": "region"}], "order_by": [
        {"expr": {"fn": "sum", "args": [{"field": "budget_amount"}]}, "direction": "desc"},
        {"expr": {"fn": "coalesce", "args": [{"field": "region"}, {"literal": "unknown"}]}, "direction": "asc"},
    ]},
])
def test_grouped_window_repair_preserves_complete_window_expressions(window):
    original = _proj({"fn": "sum", "args": [{"field": "budget_amount"}], "over": window}, "overall")
    call = QueryToolCall(
        model_id="m1", measures=["budget_amount"], dimensions=["region"],
        projection_refs=[original], where=[], having=[], sort=[],
    )
    before_window = render(original.node).split(" OVER ", 1)[1]

    assert fix_windowed_total_over_groups(call, _bundle())

    repaired = call.projection_refs[0]
    assert repaired.alias == original.alias
    assert repaired.node.over is original.node.over
    assert repaired.node.args == (FuncCall(original.node.fn, original.node.args),)
    assert render(repaired.node).split(" OVER ", 1)[1] == before_window
    _assert_projection_replay(call)
    assert not fix_windowed_total_over_groups(call, _bundle())


def test_grouped_window_average_keeps_planner_selected_meaning():
    amount = {"field": "budget_amount"}
    bare = _proj({"fn": "avg", "args": [amount], "over": {}}, "average")
    call = QueryToolCall(
        model_id="m1", measures=[], dimensions=["region"],
        projection_refs=[bare], where=[], having=[], sort=[],
    )
    assert not fix_windowed_total_over_groups(call, _bundle())
    assert call.projection_refs == [bare]

    group_average = {"fn": "avg", "args": [amount]}
    explicit = _proj({"fn": "avg", "args": [group_average], "over": {}}, "average_of_groups")
    weighted = _proj({"arith": "div", "left": {
        "fn": "sum", "args": [{"fn": "sum", "args": [amount]}], "over": {}},
        "right": {"fn": "sum", "args": [{"fn": "count", "args": [amount]}], "over": {}}}, "population_average")
    call.projection_refs = [explicit, weighted]
    assert not apply_pre_validation_repairs(call)
    assert call.projection_refs == [explicit, weighted]
    _assert_projection_replay(call)
    rows = _execute_synthetic(build_sql("sample", call), [
        ("A", "2026", 0), ("A", "2026", 100), ("B", "2026", 100), ("B", "2026", None),
    ])
    assert len(rows) == 2
    for row in rows:
        assert row[1:] == pytest.approx((75, 200 / 3))


@pytest.mark.parametrize("fn,expected", [("sum", 200), ("min", 0), ("max", 100)])
def test_grouped_window_composable_aggregates_keep_population_values(fn, expected):
    original = _proj({"fn": fn, "args": [{"field": "budget_amount"}], "over": {}}, "population")
    call = QueryToolCall(
        model_id="m1", measures=[], dimensions=["region"],
        projection_refs=[original], where=[], having=[], sort=[],
    )
    assert fix_windowed_total_over_groups(call, _bundle())
    rows = _execute_synthetic(build_sql("sample", call), [
        ("A", "2026", 0), ("A", "2026", 100), ("B", "2026", 100),
    ])
    assert len(rows) == 2
    assert [row[-1] for row in rows] == [expected, expected]


@pytest.mark.parametrize("filtered", [False, True])
def test_planner_authored_share_comparison_executes_requested_facts(filtered):
    """The planner requests every fact; the processor preserves its population."""
    predicates = ([{"name": "period", "op": "eq", "value": "2026"},
                   {"name": "region", "op": "neq", "value": "LATAM"}]
                  if filtered else [])
    typed = [normalize_filter({"op": p["op"], "left": {"field": p["name"]},
                               "right": {"literal": p["value"]}}, clause="where")
             for p in predicates]
    original = _share_comparison_projections()
    call = QueryToolCall(
        model_id="m1", measures=[], dimensions=[], where=list(predicates),
        where_refs=list(typed), having=[], sort=[], projection_refs=list(original),
    )
    assert not apply_pre_validation_repairs(call)
    assert call.projection_refs == original
    assert call.where == predicates and call.where_refs == typed
    _assert_projection_replay(call)
    rows = ([("EMEA", "2026", 10), ("NA", "2026", 20), ("LATAM", "2026", 100),
             ("EMEA", "2025", 1000), ("NA", "2025", 2000)] if filtered else
            [("EMEA", "2026", 500), ("NA", "2026", 300), ("LATAM", "2026", 100)])
    expected = ((10, 20, 33.33, 66.67, -33.33, -50, 30) if filtered else
                (500, 300, 55.56, 33.33, 22.22, 66.67, 900))
    assert _execute_synthetic(build_sql("sample", call), rows) == [expected]


@pytest.mark.parametrize("fn", ["sum", "avg", "min", "max"])
@pytest.mark.parametrize("otherwise", [0, None])
@pytest.mark.parametrize("values", [
    [("EMEA", "2026", 10), ("NA", "2026", 20)],
    [("NA", "2026", 20)],
    [("EMEA", "2026", None)],
    [("EMEA", "2026", None), ("NA", "2026", 20)],
    [],
])
def test_conditional_aggregate_value_is_preserved(fn, otherwise, values):
    node = normalize_node({"fn": fn, "args": [{
        "case": [{"when": {"op": "eq", "left": {"field": "region"},
                  "right": {"literal": "EMEA"}}, "then": {"field": "budget_amount"}}],
        "else": {"literal": otherwise},
    }]}, clause="select")
    else_sql = "NULL" if otherwise is None else "0"
    reference = f"SELECT {fn}(CASE WHEN region = 'EMEA' THEN budget_amount ELSE {else_sql} END) FROM sample"
    assert _execute_synthetic(f"SELECT {render(node)} FROM sample", values) == _execute_synthetic(reference, values)


@pytest.mark.parametrize("alias", ["part", "share", "share_pct"])
def test_output_alias_cannot_change_ratio_units(alias):
    share = _proj(
        {"fn": "ratio_to_total", "args": [{"fn": "sum", "args": [{"field": "budget_amount"}]}]},
        alias,
    )
    call = QueryToolCall(
        model_id="m1", measures=[], dimensions=["region"], where=[],
        having=[], sort=[], projection_refs=[share],
        dimension_refs=[normalize_dimension("region", taken=set())],
    )
    apply_pre_validation_repairs(call)
    rows = _execute_synthetic(build_sql("sample", call), [
        ("EMEA", "2026", 10), ("NA", "2026", 30),
    ])
    assert [row[-1] for row in rows] == [0.25, 0.75]


@pytest.mark.parametrize("alias", ["part", "share", "share_pct"])
def test_bug10948_mixed_metric_explicit_percent_returns_unit_with_total(alias):
    total = {"fn": "sum", "args": [{"fn": "sum", "args": [{"field": "budget_amount"}]}],
             "over": {}}
    share = {"fn": "ratio_to_total", "args": [{"fn": "sum", "args": [{"field": "budget_amount"}]}]}
    percent = {"fn": "round", "args": [
        {"arith": "mul", "left": share, "right": {"literal": 100}}, {"literal": 2},
    ]}
    call = QueryToolCall(
        model_id="m1", measures=["budget_amount"], dimensions=["region"],
        where=[], having=[], sort=[{"name": "budget_amount", "direction": "desc"}],
        projection_refs=[_proj(total, "overall_total"), _proj(percent, alias)],
        dimension_refs=[normalize_dimension("region", taken=set())],
    )
    apply_pre_validation_repairs(call)
    assert _execute_synthetic(build_sql("sample", call), [
        ("EMEA", "2026", 500), ("NA", "2026", 300), ("LATAM", "2026", 100),
    ]) == [("EMEA", 500, 900, 55.56), ("NA", 300, 900, 33.33), ("LATAM", 100, 900, 11.11)]


def test_bug10952_topn_cumulative_facts_keep_full_population_total():
    """Existing compiler support for the ranking recipe; live guard owns guidance."""
    amount = {"fn": "sum", "args": [{"field": "budget_amount"}]}
    total = {"fn": "sum", "args": [amount], "over": {}}
    cumulative = {"fn": "running_sum", "args": [amount], "over": {
        "order_by": [{"expr": amount, "direction": "desc"}]}}
    percent = {"fn": "round", "args": [{"arith": "mul", "left": {
        "arith": "div", "left": cumulative, "right": total},
        "right": {"literal": 100}}, {"literal": 2}]}
    call = QueryToolCall(
        model_id="m1", measures=["budget_amount"], dimensions=["region"],
        dimension_refs=[normalize_dimension("region", taken=set())],
        where=[], having=[], sort=[{"name": "budget_amount", "direction": "desc"}],
        limit=2, limit_explicit=True, projection_refs=[_proj(total, "population"),
            _proj(cumulative, "selected_amount"), _proj(percent, "selected_pct")],
    )
    apply_pre_validation_repairs(call)
    # The execution owner's sentinel is outside this compiler check.
    assert _execute_synthetic(build_sql("sample", call, sql_row_limit=2), [
        ("A", "2026", 100), ("B", "2026", 60), ("C", "2026", 20),
    ]) == [("A", 100, 180, 100, 55.56), ("B", 60, 180, 160, 88.89)]


def test_bug10953_remaining_share_returns_filtered_denominator():
    """Denominator and shares execute over the same explicitly excluded population."""
    amount = {"fn": "sum", "args": [{"field": "budget_amount"}]}
    total = {"fn": "sum", "args": [amount], "over": {}}
    percent = {"fn": "round", "args": [{"arith": "mul", "left": {
        "fn": "ratio_to_total", "args": [amount]}, "right": {"literal": 100}}, {"literal": 2}]}
    call = QueryToolCall(
        model_id="m1", measures=["budget_amount"], dimensions=["region"],
        dimension_refs=[normalize_dimension("region", taken=set())],
        where=[{"name": "region", "op": "neq", "value": "A"}], having=[],
        sort=[{"name": "budget_amount", "direction": "desc"}],
        projection_refs=[_proj(total, "remaining"), _proj(percent, "part")],
    )
    apply_pre_validation_repairs(call)
    assert _execute_synthetic(build_sql("sample", call), [
        ("A", "2026", 100), ("B", "2026", 60), ("C", "2026", 20),
    ]) == [("B", 60, 80, 75.0), ("C", 20, 80, 25.0)]


@pytest.mark.parametrize("alias", ["part", "share_pct", "total_budget_amount"])
def test_bug10953_omitted_remaining_total_is_projected_by_existing_owner(alias):
    from src.tools.expressions import normalize_filter

    amount = {"fn": "sum", "args": [{"field": "budget_amount"}]}
    percent = {"fn": "round", "args": [{"arith": "mul", "left": {
        "fn": "ratio_to_total", "args": [amount]}, "right": {"literal": 100}}, {"literal": 2}]}
    where = [{"name": "region", "op": "neq", "value": "EMEA"}]
    typed = [normalize_filter({"op": "eq", "left": {"field": "period"},
                              "right": {"literal": "2026"}}, clause="where")]
    call = QueryToolCall(
        model_id="m1", measures=["budget_amount"], dimensions=["region"],
        dimension_refs=[normalize_dimension("region", taken=set())],
        where=where, where_refs=typed, having=[],
        sort=[{"name": "budget_amount", "direction": "desc"}],
        projection_refs=[_proj(percent, alias)],
    )
    apply_pre_validation_repairs(call)
    assert _execute_synthetic(build_sql("sample", call), [
        ("EMEA", "2026", 500), ("NA", "2026", 300), ("LATAM", "2026", 100),
        ("NA", "2025", 900),
    ]) == [("NA", 300, 75.0, 400), ("LATAM", 100, 25.0, 400)]
    assert call.where == where and call.where_refs == typed
    assert len({p.alias for p in call.projection_refs}) == 2
    assert not apply_pre_validation_repairs(call)  # no duplicate denominator


def test_bug10953_existing_filtered_total_with_any_alias_is_not_duplicated():
    amount = {"fn": "sum", "args": [{"field": "budget_amount"}]}
    call = QueryToolCall(
        model_id="m1", measures=["budget_amount"], dimensions=["region"],
        dimension_refs=[normalize_dimension("region", taken=set())],
        where=[{"name": "region", "op": "neq", "value": "A"}], having=[], sort=[],
        projection_refs=[_proj({"fn": "ratio_to_total", "args": [amount]}, "ratio"),
                         _proj({"fn": "sum", "args": [amount], "over": {}}, "population")],
    )
    assert not apply_pre_validation_repairs(call)
    assert _execute_synthetic(build_sql("sample", call), [
        ("A", "2026", 100), ("B", "2026", 60), ("C", "2026", 20),
    ]) == [("B", 60, 0.75, 80), ("C", 20, 0.25, 80)]


def test_zero_else_conditional_sum_preserves_zero_for_missing_member():
    node = normalize_node(
        {
            "fn": "sum",
            "args": [
                {
                    "case": [
                        {
                            "when": {
                                "op": "eq",
                                "left": {"field": "region"},
                                "right": {"literal": "EMEA"},
                            },
                            "then": {"field": "budget_amount"},
                        }
                    ],
                    "else": {"literal": 0},
                }
            ],
        },
        clause="select",
    )
    sql = render(node)
    assert _execute_synthetic(f"SELECT {sql} FROM sample", [("NA", "2026", 10)]) == [(0,)]
    assert _execute_synthetic(f"SELECT {sql} FROM sample", [("EMEA", "2026", 10)]) == [(10,)]


def test_band_case_still_renders_as_case():
    node = normalize_node(
        {
            "case": [
                {
                    "when": {
                        "op": "gt",
                        "left": {"field": "amount"},
                        "right": {"literal": 1000},
                    },
                    "then": {"literal": "high"},
                }
            ],
            "else": {"literal": "low"},
        },
        clause="select",
    )
    sql = render(node)
    assert sql.startswith("CASE WHEN")
    assert "FILTER" not in sql


def test_grouped_member_comparison_preserves_grouping_and_member_amounts():
    diff = _proj(
        {
            "arith": "sub",
            "left": {
                "fn": "sum",
                "args": [
                    {
                        "case": [
                            {
                                "when": {
                                    "op": "eq",
                                    "left": {"field": "region"},
                                    "right": {"literal": "EMEA"},
                                },
                                "then": {"field": "budget_amount"},
                            }
                        ],
                        "else": {"literal": 0},
                    }
                ],
            },
            "right": {
                "fn": "sum",
                "args": [
                    {
                        "case": [
                            {
                                "when": {
                                    "op": "eq",
                                    "left": {"field": "region"},
                                    "right": {"literal": "NA"},
                                },
                                "then": {"field": "budget_amount"},
                            }
                        ],
                        "else": {"literal": 0},
                    }
                ],
            },
        },
        "budget_difference",
    )
    dim = normalize_dimension("region", taken=set())
    call = QueryToolCall(
        model_id="m1",
        measures=["budget_amount"],
        dimensions=["region"],
        where=[{"op": "in", "name": "region", "value": ["EMEA", "NA"]}],
        having=[],
        sort=[],
        dimension_refs=[dim],
        projection_refs=[diff],
    )
    assert apply_pre_validation_repairs(call) is True
    assert call.dimensions == ["region"]
    assert call.dimension_refs == [dim]
    assert call.measures == ["budget_amount"]
    aliases = [p.alias for p in call.projection_refs]
    assert "budget_difference" in aliases
    assert "emea_budget_amount" in aliases
    assert "na_budget_amount" in aliases
    rows = _execute_synthetic(build_sql("sample", call), [
        ("EMEA", "2026", 500), ("NA", "2026", 300),
    ])
    amounts = {row[0]: dict(zip(aliases, row[2:])) for row in rows}
    assert amounts == {
        "EMEA": {"budget_difference": 500, "emea_budget_amount": 500, "na_budget_amount": 0},
        "NA": {"budget_difference": -300, "emea_budget_amount": 0, "na_budget_amount": 300},
    }



@pytest.mark.parametrize("dimensions", [[], ["rate_period"]])
def test_rate_comparison_preserves_requested_grouping_sort_and_eight_facts(dimensions):
    """The planner owns grouping and ordering; invalid scalar sorts reach the router."""
    def amount(measure, period):
        return {"fn": "sum", "args": [{"case": [{
            "when": {"op": "eq", "left": {"field": "rate_period"},
                     "right": {"literal": period}},
            "then": {"field": measure},
        }], "else": {"literal": 0}}]}

    n0, d0 = amount("rate_numerator", "P0"), amount("rate_denominator", "P0")
    n1, d1 = amount("rate_numerator", "P1"), amount("rate_denominator", "P1")
    r0 = {"arith": "div", "left": n0,
          "right": {"fn": "nullif", "args": [d0, {"literal": 0}]}}
    r1 = {"arith": "div", "left": n1,
          "right": {"fn": "nullif", "args": [d1, {"literal": 0}]}}
    difference = {"arith": "sub", "left": r1, "right": r0}
    projections = [
        _proj(n0, "numerator_p0"), _proj(d0, "denominator_p0"),
        _proj(n1, "numerator_p1"), _proj(d1, "denominator_p1"),
        _proj(r0, "ratio_p0"), _proj(r1, "ratio_p1"),
        _proj({"arith": "mul", "left": difference, "right": {"literal": 100}}, "pp_delta"),
        _proj({"arith": "mul", "left": {"arith": "div", "left": difference,
              "right": {"fn": "nullif", "args": [r0, {"literal": 0}]}},
              "right": {"literal": 100}}, "relative_pct"),
    ]
    predicates = [{"name": "rate_period", "op": "in", "value": ["P0", "P1"]}]
    call = QueryToolCall(
        model_id="m1", measures=[], dimensions=dimensions,
        dimension_refs=[normalize_dimension(d, taken=set()) for d in dimensions],
        projection_refs=projections, where=predicates, having=[],
        sort=[{"name": "rate_period", "direction": "asc"},
              {"name": "ratio_p1", "direction": "desc"}],
    )
    assert not apply_pre_validation_repairs(call)
    assert call.sort == [{"name": "rate_period", "direction": "asc"},
                         {"name": "ratio_p1", "direction": "desc"}]
    assert call.dimensions == dimensions
    assert call.where == predicates
    assert call.projection_refs == projections
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE sample (rate_period TEXT, rate_numerator INTEGER, rate_denominator INTEGER)")
        db.executemany("INSERT INTO sample VALUES (?, ?, ?)", [
            ("P0", 30, 100), ("P1", 33, 100), ("P2", 999, 1),
        ])
        if not dimensions:
            call.sort = [{"name": "ratio_p1", "direction": "desc"}]
        rows = db.execute(build_sql("sample", call)).fetchall()
    if dimensions:
        assert rows == [("P0", 30, 100, 0, 0, .30, None, None, None),
                        ("P1", 0, 0, 33, 100, None, .33, None, None)]
    else:
        assert len(rows) == 1
        assert rows[0] == pytest.approx((30, 100, 33, 100, .30, .33, 3, 10))


@pytest.mark.parametrize("variant", ["window", "output_alias", "other_group"])
def test_member_projections_preserve_ordering_contracts(variant):
    """Bug-10825: retain window ordering, selected aliases and grouped plans."""
    expression = {"fn": "sum", "args": [{"case": [{
        "when": {"op": "eq", "left": {"field": "period"}, "right": {"literal": "P0"}},
        "then": {"field": "budget_amount"},
    }], "else": {"literal": 0}}]}
    if variant == "window":
        expression["over"] = {}
    alias = "period" if variant == "output_alias" else "amount"
    dimensions = ["region"] if variant == "other_group" else []
    sort = [{"name": "region" if variant == "other_group" else "period", "direction": "asc"}]
    call = QueryToolCall(
        model_id="m1", measures=[], dimensions=dimensions,
        dimension_refs=[normalize_dimension(d, taken=set()) for d in dimensions],
        projection_refs=[_proj(expression, alias)], where=[], having=[], sort=sort,
    )
    apply_pre_validation_repairs(call)
    assert call.sort == sort


def test_fix_windowed_total_over_groups_nests_aggregate():
    """Bug-10827: sum(field) OVER () beside GROUP BY becomes sum(sum(field)) OVER ()."""
    total = _proj(
        {"fn": "sum", "args": [{"field": "budget_amount"}], "over": {}},
        "total_budget",
    )
    share = normalize_projection(
        {
            "expr": {
                "fn": "ratio_to_total",
                "args": [{"fn": "sum", "args": [{"field": "budget_amount"}]}],
            },
            "alias": "share_of_total",
        },
        taken={"total_budget"},
    )
    dim = normalize_dimension("region", taken=set())
    call = QueryToolCall(
        model_id="m1",
        measures=["budget_amount"],
        dimensions=["region"],
        where=[],
        having=[],
        sort=[],
        dimension_refs=[dim],
        projection_refs=[total, share],
    )
    assert fix_windowed_total_over_groups(call, _bundle()) is True
    assert 'SUM(SUM("budget_amount")) OVER ()' in call.projection_refs[0].render_select()
    assert call.projection_refs[0].alias == "total_budget"


def test_explicit_percentage_expression_preserves_units():
    """The planner requests percentages through typed arithmetic, not aliases."""
    share = normalize_projection(
        {
            "expr": {
                "fn": "round",
                "args": [{"arith": "mul", "left": {
                    "fn": "ratio_to_total",
                    "args": [{"fn": "sum", "args": [{"field": "budget_amount"}]}],
                }, "right": {"literal": 100}}, {"literal": 2}],
            },
            "alias": "share_of_total",
        },
        taken=set(),
    )
    call = QueryToolCall(
        model_id="m1",
        measures=[],
        dimensions=["region"],
        where=[],
        having=[],
        sort=[],
        dimension_refs=[normalize_dimension("region", taken=set())],
        projection_refs=[share],
    )
    apply_pre_validation_repairs(call)
    rows = _execute_synthetic(build_sql("sample", call), [
        ("EMEA", "2026", 10), ("NA", "2026", 30),
    ])
    assert [row[-1] for row in rows] == [25.0, 75.0]
    assert call.projection_refs[0].alias == "share_of_total"


@pytest.mark.parametrize("alias", ["gap", "change_pp"])
@pytest.mark.parametrize("baseline,expected", [(30, (0.33, 0.30, 3, 10)), (0, (0.33, 0, 33, None))])
def test_temporal_canonical_rates_execute_distinct_pp_and_relative_units(alias, baseline, expected):
    """Allowed planner recipe; the compiler already supports these expressions.

    Bug-10956's prompt fix still requires a changed-candidate live answer. This
    guard proves the existing parser/compiler executes explicit units without
    alias scaling, rounded inputs or a narrator calculation.
    """
    import json
    from src.tools.spec import parse_tool_call

    def period_sum(field, period):
        return {"fn": "sum", "args": [{"case": [{"when": {
            "op": "eq", "left": {"field": "period"}, "right": {"literal": period}},
            "then": {"field": field}}]}]}
    def divide(n, d):
        return {"arith": "div", "left": n, "right": {"fn": "nullif", "args": [d, {"literal": 0}]}}
    current = divide(period_sum("numerator", "P1"), period_sum("denominator", "P1"))
    prior = divide(period_sum("numerator", "P0"), period_sum("denominator", "P0"))
    delta = {"arith": "sub", "left": current, "right": prior}
    def percent(expr):
        return {"arith": "mul", "left": expr, "right": {"literal": 100}}
    call = parse_tool_call(json.dumps({"query": {
        "model_id": "m1", "measures": [], "dimensions": [],
        "projections": [{"expr": expr, "alias": name} for name, expr in (
            ("current", current), ("baseline", prior), (alias, percent(delta)),
            ("relative", percent(divide(delta, prior))))],
        "where": [{"name": "period", "op": "in", "value": ["P0", "P1"]}],
    }}))
    apply_pre_validation_repairs(call)
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE sample (period TEXT, numerator NUMERIC, denominator NUMERIC)")
        db.executemany("INSERT INTO sample VALUES (?, ?, ?)", [("P0", baseline, 100), ("P1", 33, 100)])
        cursor = db.execute(build_sql("sample", call))
        actual = dict(zip([column[0] for column in cursor.description], cursor.fetchone()))
    # Existing prevalidation can expose denominator facts before the authored
    # projections; bind observations to executed column keys, not their offsets.
    for name, wanted in zip(("current", "baseline", alias, "relative"), expected):
        value = actual[name]
        assert (value is None if wanted is None else value == pytest.approx(wanted)), (actual, expected)
