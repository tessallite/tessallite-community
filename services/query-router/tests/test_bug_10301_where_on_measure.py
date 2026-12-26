"""Bug-10301: filtered row/count queries use the caller's model relation.

The former emergency refusal prevented a lost WHERE but blocked pocket sizing.
Guard the intended answer through parse -> persona bind -> rewrite -> execution,
including a measure used only by WHERE. Reuse the existing model/graph fixtures.
SQLite is the disposable executor for this ordinary SQL subset, not live-stack
or PostgreSQL security evidence. Test escape: old fixtures expected the refusal
and did not bind the actual count shapes. Tier: T3.
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import types
from unittest.mock import AsyncMock, patch

import pytest
import sqlglot
from fastapi import HTTPException

from label_ids import label_id
from shared.data_quality.model_query import ModelQueryTarget
from shared.data_quality.validator import render_custom_sql
from shared.pocket.predicate_sql import pocket_count_sql
from src.ir.logical_query import SemanticBindingError, UnsupportedSQL
from src.parsing.sql_parser import parse_sql_to_ir
from src.rewrite.source_sql import rewrite_for_source
from src.security.persona_gate import bind_query_with_persona_surface, merge_default_filters
from test_bug_10286_passthrough_over_model_relation import _PersonaGraphDB
from test_render_golden import _attach_deployed_shape, _bound, _dim, _fact_db, _meas, _uda, MODEL_ID

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

# Passing duplicates, strict boundary, below threshold, NULL and another row scope.
_ROWS = [(20000, "r1", 2), (20000, "r1", 2), (10000, "r1", 1),
         (9000, "r1", 1), (None, "r1", 1), (30000, "r2", 1)]


def _run(sql, rows=_ROWS):
    with sqlite3.connect(":memory:") as db:
        db.execute("ATTACH DATABASE ':memory:' AS demo")
        db.execute('CREATE TABLE demo.sales (amount NUMERIC, region TEXT, qty INTEGER)')
        db.executemany("INSERT INTO demo.sales VALUES (?, ?, ?)", rows)
        cursor = db.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0])
        return [c[0] for c in cursor.description], cursor.fetchall()


def _persona(*, default_filters=None, exclude_measure=False):
    return types.SimpleNamespace(
        id="count-persona", model_id=MODEL_ID, name="Scoped count",
        included_dimension_ids=[label_id("d-region")],
        included_measure_ids=[label_id("m-quantity" if exclude_measure else "m-line_total")],
        included_hierarchy_ids=[], default_filters=default_filters or {},
        includes_hidden_columns=False,
    )


async def _query(sql, *, name="line_total", uda=False, persona=None, hidden=False, hidden_dimension=False,
                 default_agg="sum", semi_additive=None):
    amount = _meas(
        name, default_agg=default_agg, source_column_id=None if uda else label_id("c-amount"),
        user_defined_attribute_id=label_id("u-line") if uda else None,
    )
    amount.semi_additive_behavior = semi_additive
    quantity = _meas("quantity", source_column_id=label_id("c-qty"))
    region = _dim("region", source_column_id=label_id("c-region"))
    attrs = [_uda("u-line", "line_value", "t-fact", "amount * qty", output_data_type="numeric")] if uda else []
    graph = _fact_db(dimensions=[region], measures=[amount, quantity], udas=attrs)
    fixture = _bound(measures=[amount, quantity], dimensions=[region])
    _attach_deployed_shape(fixture, graph)
    fixture.deployed_shape.semantic_programs = []
    fixture.deployed_shape.fact_groups = []
    if hidden:
        fixture.deployed_shape.hidden_column_ids = {label_id("c-amount")}
        fixture.deployed_shape.columns_by_id[str(label_id("c-amount"))]["hidden_reason"] = "explicit"
    if hidden_dimension:
        fixture.deployed_shape.hidden_column_ids.add(label_id("c-region"))
        fixture.deployed_shape.columns_by_id[str(label_id("c-region"))]["hidden_reason"] = "join"
    db = _PersonaGraphDB(
        tables=graph.tables, columns=graph.columns, dimensions=graph.dimensions,
        measures=graph.measures, udas=graph.udas,
    )
    query = parse_sql_to_ir(sql, str(MODEL_ID))
    with patch("src.semantic.binder._load_model", AsyncMock(return_value=fixture.model)), patch(
        "src.semantic.binder.resolve_deployed_shape", AsyncMock(return_value=fixture.deployed_shape),
    ):
        bound = await bind_query_with_persona_surface(query, db, persona=persona)
    if persona is not None:
        merge_default_filters(persona, bound)
    return bound, db


async def _answer(sql, **kwargs):
    bound, db = await _query(sql, **kwargs)
    return _run(await rewrite_for_source(bound, db, target_dialect="postgres"))


@pytest.mark.parametrize("aggregation,amounts,expected", [
    ("count", [-10, 20], 0),
    ("sum", [-10, 20], 0),
    ("sum", [-10, 5], 1),
])
async def test_quality_example_checks_the_completed_measure(aggregation, amounts, expected):
    catalog = Path(__file__).resolve().parents[3] / "frontend/src/i18n/en/panels.json"
    example = json.loads(catalog.read_text(encoding="utf-8"))["dataQuality.formPlaceholderMeasureSql"]
    persona = _persona()
    target = ModelQueryTarget(
        relation="", expected_deployments={}, persona_id=persona.id, data_type="numeric",
        model_ref='"golden"', field_ref='"line_total"',
    )
    bound, db = await _query(render_custom_sql(example, target), persona=persona, default_agg=aggregation)
    sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    _, result = _run(sql, [(amount, "r1", 1) for amount in amounts])
    assert result == [(expected,)]


@pytest.mark.parametrize("name,uda", [("amount", False), ("line_total", False), ("line_total", True)])
async def test_row_query_and_both_count_forms_keep_the_measure_predicate(name, uda):
    row_query = f"SELECT * FROM golden WHERE {name} > 10000"
    _, rows = await _answer(row_query, name=name, uda=uda)
    assert len(rows) == 3
    for count in [f"SELECT COUNT(*) AS n FROM golden WHERE {name} > 10000", pocket_count_sql(row_query, "n")]:
        columns, result = await _answer(count, name=name, uda=uda)
        assert columns == ["n"]
        assert result == [(3,)]


@pytest.mark.parametrize("wrapped", [False, True])
async def test_count_returns_scalar_zero_for_no_matching_rows(wrapped):
    rows = "SELECT * FROM golden WHERE line_total > 50000"
    sql = pocket_count_sql(rows, "n") if wrapped else "SELECT COUNT(*) AS n FROM golden WHERE line_total > 50000"
    assert await _answer(sql) == (["n"], [(0,)])


@pytest.mark.parametrize("wrapped", [False, True])
async def test_count_keeps_the_persona_default_filter(wrapped):
    rows = "SELECT * FROM golden WHERE line_total > 10000"
    sql = pocket_count_sql(rows, "n") if wrapped else "SELECT COUNT(*) AS n FROM golden WHERE line_total > 10000"
    assert await _answer(sql, persona=_persona(default_filters={str(label_id("d-region")): "r1"})) == (["n"], [(2,)])


@pytest.mark.parametrize("hidden", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
async def test_count_cannot_restore_a_measure_outside_the_bound_surface(hidden, wrapped):
    rows = "SELECT * FROM golden WHERE line_total > 10000"
    sql = pocket_count_sql(rows, "n") if wrapped else "SELECT COUNT(*) AS n FROM golden WHERE line_total > 10000"
    if hidden:
        with pytest.raises(SemanticBindingError):
            await _query(sql, hidden=True)
    else:
        with pytest.raises(HTTPException) as denied:
            await _query(sql, persona=_persona(exclude_measure=True))
        assert denied.value.status_code == 403
        assert denied.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"


async def test_dimension_filter_still_counts_the_same_rows():
    assert await _answer("SELECT COUNT(*) AS n FROM golden WHERE region = 'r1'") == (["n"], [(5,)])


async def test_explicit_ungrouped_aggregate_keeps_row_filter_semantics():
    assert await _answer("SELECT SUM(line_total) AS n FROM golden WHERE line_total > 10000") == (["n"], [(70000,)])


async def test_coalesced_count_with_measure_filter_has_a_governed_answer():
    """Bug-13274: a passthrough expression must not strand a model measure at source."""
    assert await _answer(
        "SELECT COALESCE(COUNT(*), 0) AS n FROM golden WHERE line_total > 10000"
    ) == (["n"], [(3,)])


@pytest.mark.parametrize("agg", ["count", "count_distinct"])
async def test_passthrough_count_refuses_a_counting_measure_even_when_physical_name_matches(agg):
    """Bug-13274: matching source names cannot bypass row-level eligibility."""
    bound, db = await _query(
        "SELECT COALESCE(COUNT(*), 0) AS n FROM golden WHERE amount > 10000",
        name="amount", default_agg=agg,
    )
    with pytest.raises(SemanticBindingError, match="counting measure"):
        await rewrite_for_source(bound, db, target_dialect="postgres")


async def test_same_named_dimension_precedes_counting_measure_in_where():
    """Bug-13274: a dimension predicate cannot inherit its measure namesake's refusal."""
    assert await _answer(
        "SELECT COUNT(*) AS n FROM golden WHERE region = 'r1' AND quantity > 1",
        name="region", default_agg="count",
    ) == (["n"], [(2,)])


@pytest.mark.parametrize("agg", ["count", "count_distinct"])
@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("condition", ["line_total > 10000", "line_total + 1 > 10001"])
async def test_counting_measure_cannot_filter_rows(agg, wrapped, condition):
    # A counting measure's row expression is the counted column, not a count.
    rows = f"SELECT * FROM golden WHERE {condition}"
    sql = pocket_count_sql(rows, "n") if wrapped else f"SELECT COUNT(*) AS n FROM golden WHERE {condition}"
    bound, db = await _query(sql, default_agg=agg)
    with pytest.raises(SemanticBindingError, match="counting measure"):
        await rewrite_for_source(bound, db, target_dialect="postgres")


async def test_grouped_bare_measure_is_not_forwarded_as_an_ungrouped_column():
    bound, db = await _query("SELECT region, line_total FROM golden WHERE line_total > 0 GROUP BY region")
    with pytest.raises(SemanticBindingError, match="without an aggregate"):
        await rewrite_for_source(bound, db, target_dialect="postgres")


@pytest.mark.parametrize("uda", [False, True])
@pytest.mark.parametrize("default_filters,expected", [
    (None, [("r1", 40000, 2), ("r2", 30000, 1)]),
    ({str(label_id("d-region")): "r1"}, [("r1", 40000, 2)]),
])
async def test_grouped_totals_count_only_the_rows_the_measure_condition_keeps(uda, default_filters, expected):
    """Bug-10307. Expected values worked out by hand from ``_ROWS``. With the
    attribute, a row's value is amount * qty: 40000, 40000, 10000, 9000, 30000."""
    if uda:
        expected = [(r, 80000 if r == "r1" else v, n) for r, v, n in expected]
    persona = _persona(default_filters=default_filters) if default_filters else None
    assert await _answer(
        "SELECT region, SUM(line_total) AS v, COUNT(*) AS n FROM golden "
        "WHERE line_total > 10000 GROUP BY region ORDER BY region",
        uda=uda, persona=persona,
    ) == (["region", "v", "n"], expected)


@pytest.mark.parametrize("default_filters,expected", [
    (None, [("r1", 4), ("r2", 1)]),
    ({str(label_id("d-region")): "r1"}, [("r1", 4)]),
])
@pytest.mark.parametrize("condition", [
    "line_total > 10000", "line_total + 1 > 10001", "ABS(line_total) > 10000",
    "(line_total > 10000 OR region = 'none')",
])
async def test_a_measure_named_only_in_the_condition_filters_rows_in_every_form(
    condition, default_filters, expected,
):
    """Bug-19479: only the plain comparison was recognised; the measure's name
    went to the source as written in the other forms."""
    persona = _persona(default_filters=default_filters) if default_filters else None
    if persona is not None:
        persona.included_measure_ids.append(label_id("m-quantity"))
    assert await _answer(
        f"SELECT region, SUM(quantity) AS v FROM golden WHERE {condition} GROUP BY region ORDER BY region",
        persona=persona,
    ) == (["region", "v"], expected)


@pytest.mark.parametrize("condition", ["line_total > 10000", "line_total + 1 > 10001"])
async def test_a_closing_balance_cannot_filter_rows(condition):
    bound, db = await _query(
        f"SELECT region, SUM(quantity) AS v FROM golden WHERE {condition} GROUP BY region",
        semi_additive="last_non_empty",
    )
    with pytest.raises(UnsupportedSQL, match="'line_total' is a semi-additive measure"):
        await rewrite_for_source(bound, db, target_dialect="postgres")


@pytest.mark.parametrize("condition", ["line_total > 10000", "line_total + 1 > 10001"])
async def test_grouped_condition_on_a_measure_outside_the_persona_is_refused(condition):
    with pytest.raises(HTTPException) as denied:
        await _query(
            f"SELECT region, COUNT(*) AS n FROM golden WHERE {condition} GROUP BY region",
            persona=_persona(exclude_measure=True),
        )
    assert denied.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"


async def test_explicit_hidden_join_key_filter_does_not_expand_the_star():
    rows = "SELECT * FROM golden WHERE line_total > 10000 AND region = 'r1'"
    columns, result = await _answer(rows, hidden_dimension=True)
    assert columns == ["line_total", "quantity"]
    assert len(result) == 2
    for sql in ["SELECT COUNT(*) AS n FROM golden WHERE line_total > 10000 AND region = 'r1'", pocket_count_sql(rows, "n")]:
        assert await _answer(sql, hidden_dimension=True) == (["n"], [(2,)])


@pytest.mark.parametrize("wrapped", [False, True, "grouped", "arithmetic"])
async def test_count_keeps_row_security_on_the_inner_source_scan(wrapped):
    from src.routing.router import _inject_security_where
    from src.security import CompiledPredicate

    rows = "SELECT * FROM golden WHERE line_total > 10000"
    query = pocket_count_sql(rows, "n") if wrapped is True else "SELECT COUNT(*) AS n FROM golden WHERE line_total > 10000"
    if wrapped == "grouped":
        query += " GROUP BY region"
    elif wrapped == "arithmetic":
        query = query.replace("line_total > 10000", "line_total + 1 > 10001")
    bound, db = await _query(query)
    owners = (("region", "sales"),)
    sql = await rewrite_for_source(bound, db, target_dialect="postgres", security_column_owners=owners)
    secured = _inject_security_where(sql, CompiledPredicate(
        sql_expression="\"region\" = 'r1'", active_rule_ids=("count-row-rule",),
        security_dimension_columns=("region",), security_column_owners=owners,
    ))
    assert _run(secured) == (["n"], [(2,)])
