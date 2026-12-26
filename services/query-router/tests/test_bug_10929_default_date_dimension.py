"""Bug-10929: a semi-additive measure works from its own default date dimension.

The router used to pick one time dimension for the whole model (the finest
grain) and order every balance by it. A model with several dates got an
arbitrary one, a model whose finest time dimension had no source column got
"no resolvable time dimension", and min / max / average fell back silently to
a plain aggregate over the rows. The measure's own setting was ignored.

Now each measure's default date dimension (a physical column or a user-defined
attribute, read from the deployed measure) defines "last" and the per-date
totals for all five behaviours. A date on the report only groups. A measure
with no default date, with one the caller's persona surface does not hold, or
with one that cannot be joined, is refused with a message naming the measure
and the setting. No number is returned in those cases.

Test escape: every fixture had exactly one date column and one row per date,
and the per-measure setting was never set, so the model-wide pick and the
setting could not disagree. Guard: this file compiles real queries through
parse -> persona surface -> binder -> source SQL and EXECUTES them (SQLite runs
the canonical SQL unchanged) on a fact with three dates that order the rows
differently, comparing with an independent reference. Tier: T3 (wrong numbers,
column security).
"""
from __future__ import annotations

import sqlite3
import types
import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest

from conftest import attach_fixture_deployed_shape
from result_fakes import ScalarResult

from shared.db.models import (
    DataSource,
    Join,
    Measure,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
    data_tag_columns,
)
from src.ir.logical_query import SemanticBindingError
from src.parsing.sql_parser import parse_sql_to_ir
from src.rewrite.calendar_support import _semi_additive_agg
from src.rewrite.query_rewriter import _build_source_sql
from src.security.persona_gate import bind_query_with_persona_surface
from src.semantic.binder import bind_query_to_model
from label_ids import label_id

pytestmark = pytest.mark.unit

# column id -> (table id, column name, type)
_COLUMNS = {
    label_id("c-snap"): (label_id("t-fact"), "snap_date", "date"),
    label_id("c-book"): (label_id("t-fact"), "book_date", "date"),
    label_id("c-alt"): (label_id("t-fact"), "alt_date", "date"),
    label_id("c-month"): (label_id("t-fact"), "snap_month", "text"),
    label_id("c-account"): (label_id("t-fact"), "account", "text"),
    label_id("c-region"): (label_id("t-fact"), "region", "text"),
    label_id("c-bal"): (label_id("t-fact"), "bal", "numeric"),
    label_id("c-acct-id"): (label_id("t-acct"), "account_id", "text"),
    label_id("c-review"): (label_id("t-acct"), "review_date", "date"),
    label_id("c-orphan"): (label_id("t-orphan"), "orphan_date", "date"),
}
_TABLES = {
    label_id("t-fact"): ("main.bal_fact", "bal_fact", "fact"),
    label_id("t-acct"): ("main.acct_dim", "acct_dim", "dim_detail"),
    label_id("t-orphan"): ("main.orphan", "orphan", "dim_detail"),
}
_UDA_ID = label_id("u-effective")

RULES = {
    "closing": "last_non_empty",
    "opening": "first_non_empty",
    "low": "min",
    "high": "max",
    "avg_bal": "avg_of_children",
}


def _dim(id_, name, column_id=None, time_grain=None, uda_id=None):
    return types.SimpleNamespace(
        id=id_, model_id=label_id("m1"), name=name, display_name=name,
        source_column_id=column_id, user_defined_attribute_id=uda_id,
        is_time_dim=time_grain is not None, time_grain=time_grain,
    )


def _measure(name, behavior, *, date_column=None, date_uda=None):
    return types.SimpleNamespace(
        id=label_id(f"m-{name}"), model_id=label_id("m1"), name=name, display_name=name,
        measure_type="standard", default_agg="sum", is_additive=behavior is None,
        source_column_id=label_id("c-bal"), user_defined_attribute_id=None,
        expression=None, calc_agg_mode=None, variant_kind=None,
        variant_of_measure_id=None, variant_n=None, is_invalid=False,
        invalid_reason=None, semi_additive_behavior=behavior,
        semi_additive_account_column_id=None, resolved_date_col_id=None,
        date_dimension_column_id=date_column, date_dimension_uda_id=date_uda,
        resolved_calendar_id=None, calendar_model_table_id=None,
    )


# The model has three day-grain dates on the fact. ``snap_date`` sorts first by
# name and by declaration, so a model-wide "finest time dimension" pick would
# choose it; the measures below deliberately work from the others.
DIMENSIONS = [
    _dim(label_id("d-snap"), "snap_date", label_id("c-snap"), "day"),
    _dim(label_id("d-book"), "book_date", label_id("c-book"), "day"),
    _dim(label_id("d-month"), "snap_month", label_id("c-month"), "month"),
    _dim(label_id("d-account"), "account", label_id("c-account")),
    _dim(label_id("d-region"), "region", label_id("c-region")),
    _dim(label_id("d-review"), "review_date", label_id("c-review"), "day"),
    _dim(label_id("d-effective"), "effective_date", None, "day", uda_id=_UDA_ID),
]
MEASURES = (
    # One measure per behaviour on each of two different dates.
    [_measure(f"{name}_snap", rule, date_column=label_id("c-snap")) for name, rule in RULES.items()]
    + [_measure(f"{name}_book", rule, date_column=label_id("c-book")) for name, rule in RULES.items()]
    + [_measure(f"{name}_none", rule) for name, rule in RULES.items()]
    + [
        _measure("closing_uda", "last_non_empty", date_uda=_UDA_ID),
        _measure("closing_review", "last_non_empty", date_column=label_id("c-review")),
        _measure("closing_orphan", "last_non_empty", date_column=label_id("c-orphan")),
        _measure("flow", None),
    ]
)


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return ScalarResult(self._rows)

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _FakeDB:
    """Serves the physical graph. ``measures`` stands for the DRAFT rows."""

    def __init__(self, measures=None, restricted_columns=None):
        self._measures = MEASURES if measures is None else measures
        self._restricted = restricted_columns

    async def execute(self, stmt):
        descriptions = getattr(stmt, "column_descriptions", None) or [{}]
        entity = descriptions[0].get("entity")
        if entity is ModelTable:
            return _Result([
                types.SimpleNamespace(
                    id=tid, model_id=label_id("m1"), physical_name=physical, alias=alias,
                    table_type=kind, source_id=label_id("s1"),
                )
                for tid, (physical, alias, kind) in _TABLES.items()
            ])
        if entity is ModelColumn:
            return _Result([
                types.SimpleNamespace(
                    id=cid, model_table_id=tid, column_name=name, data_type=dtype,
                )
                for cid, (tid, name, dtype) in _COLUMNS.items()
            ])
        if entity is Measure:
            return _Result(self._measures)
        if entity is Join:
            return _Result([types.SimpleNamespace(
                id=label_id("j-acct"), model_id=label_id("m1"), left_table_id=label_id("t-fact"),
                right_table_id=label_id("t-acct"), left_column_id=label_id("c-account"),
                right_column_id=label_id("c-acct-id"), join_type="left",
                cardinality="many_to_one", population_participation=None,
            )])
        if entity is UserDefinedAttribute:
            return _Result([types.SimpleNamespace(
                id=_UDA_ID, model_id=label_id("m1"), table_id=label_id("t-fact"), name="effective_date",
                expression="COALESCE(alt_date, snap_date)", output_data_type="date",
                validated=True, validation_error=None,
            )])
        if entity is DataSource:
            return _Result([])
        if descriptions[0].get("expr") is data_tag_columns.c.model_column_id:
            return _Result(self._restricted or [])
        return _Result([])

    async def get(self, model_cls, pk):
        return None


def _shape(measures=None):
    from src.semantic.snapshot_resolver import DeployedShape

    names = {name for _tid, name, _dtype in _COLUMNS.values()}
    return DeployedShape(
        measures=MEASURES if measures is None else measures,
        dimensions=DIMENSIONS,
        hidden_column_ids=set(),
        physical_columns_all=names,
        physical_columns_visible=names,
        hierarchy_rows=[],
        columns_by_id={
            cid: {"id": cid, "column_name": name, "data_type": dtype}
            for cid, (_tid, name, dtype) in _COLUMNS.items()
        },
    )


def _binder_patches(shape):
    model = types.SimpleNamespace(
        id=label_id("m1"), slug="bank", display_name="bank",
        deployed_version_id="v1", project=None,
    )
    stack = ExitStack()
    stack.enter_context(patch(
        "src.semantic.binder._load_model", new=AsyncMock(return_value=model),
    ))
    stack.enter_context(patch(
        "src.semantic.binder.resolve_deployed_shape",
        new=AsyncMock(return_value=shape),
    ))
    return stack


async def _source_sql(raw_sql, *, deployed=None, draft=None, persona=None,
                      restricted_columns=None):
    shape = _shape(deployed)
    lq = parse_sql_to_ir(raw_sql, str(label_id("m1")), protocol="jdbc")
    db = _FakeDB(draft, restricted_columns)
    with _binder_patches(shape):
        if persona is None:
            bound = await bind_query_to_model(lq, AsyncMock(), include_hidden=False)
        else:
            bound = await bind_query_with_persona_surface(lq, db, persona=persona)
    surface = bound.persona_date_surface
    await attach_fixture_deployed_shape(bound, db)
    bound.deployed_shape.dimensions = DIMENSIONS
    bound.deployed_shape.measures = shape.measures
    bound.persona_date_surface = surface
    return await _build_source_sql(bound, db, target_dialect="postgres")


# snap_date, book_date, alt_date, account, region, bal, review_date
# The three fact dates order the rows differently, and the accounts' review
# dates differ again, so every default date gives a different closing balance.
ROWS = [
    ("2025-01-31", "2025-03-10", None,         "A", "EU", 100, "2024-06-01"),
    ("2025-01-31", "2025-03-10", None,         "B", "EU", 50,  "2024-09-01"),
    ("2025-02-28", "2025-02-05", "2025-01-01", "A", "EU", 120, "2024-06-01"),
    ("2025-02-28", "2025-02-05", "2025-01-01", "B", "EU", 70,  "2024-09-01"),
    ("2025-03-31", "2025-01-20", "2024-12-01", "A", "EU", 130, "2024-06-01"),
    ("2025-01-15", "2025-02-01", None,         "C", "US", 10,  "2024-07-01"),
    ("2025-02-10", "2025-01-02", "2025-05-01", "C", "US", 30,  "2024-07-01"),
    ("2025-02-10", "2025-01-02", "2025-05-01", "D", "US", 5,   "2024-08-01"),
    ("2025-02-20", "2025-04-01", None,         "D", "US", None, "2024-08-01"),
]
_SNAP, _BOOK, _ALT, _ACCOUNT, _REGION, _BAL, _REVIEW = range(7)


def _execute(sql: str, rows=ROWS):
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE bal_fact (snap_date TEXT, book_date TEXT, alt_date TEXT, "
            "snap_month TEXT, account TEXT, region TEXT, bal NUMERIC)"
        )
        conn.execute("CREATE TABLE acct_dim (account_id TEXT, review_date TEXT)")
        conn.execute("CREATE TABLE orphan (orphan_date TEXT)")
        conn.executemany(
            "INSERT INTO bal_fact VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(r[_SNAP], r[_BOOK], r[_ALT], r[_SNAP][:7], r[_ACCOUNT], r[_REGION], r[_BAL])
             for r in rows],
        )
        conn.executemany(
            "INSERT INTO acct_dim VALUES (?, ?)",
            sorted({(r[_ACCOUNT], r[_REVIEW]) for r in rows}),
        )
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _reference(rows, date_of, key) -> dict:
    """The documented rule, computed independently: total each date (as the
    measure's default date gives it) across the rows of the group, then apply
    the behaviour to those dates. Rows with no date or no value take no part."""
    groups: dict = {}
    for row in rows:
        groups.setdefault(key(row), []).append((date_of(row), row[_BAL]))
    out: dict = {}
    for group, items in groups.items():
        totals: dict[str, float] = {}
        for date, value in items:
            if date is None or value is None:
                continue
            totals[date] = totals.get(date, 0) + value
        dates = sorted(totals)
        out[group] = {
            "closing": totals[dates[-1]] if dates else None,
            "opening": totals[dates[0]] if dates else None,
            "low": min(totals.values()) if dates else None,
            "high": max(totals.values()) if dates else None,
            "avg_bal": sum(totals.values()) / len(dates) if dates else None,
        }
    return out


_DATES = {
    "snap": lambda r: r[_SNAP],
    "book": lambda r: r[_BOOK],
}
_GRAINS = [
    ("region", lambda r: (r[_REGION],)),
    ("account", lambda r: (r[_ACCOUNT],)),
    ("region, account", lambda r: (r[_REGION], r[_ACCOUNT])),
    # A date on the report that is NOT the measure's default date: it groups.
    ("snap_month", lambda r: (r[_SNAP][:7],)),
    ("snap_date", lambda r: (r[_SNAP],)),
    ("region, snap_month", lambda r: (r[_REGION], r[_SNAP][:7])),
]


def _close(actual, expected):
    if expected is None:
        return actual is None
    return actual is not None and abs(float(actual) - float(expected)) < 1e-9


# ---------------------------------------------------------------------------
# Known answers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_grand_total_follows_each_measures_own_date():
    """The issue's statement: a grand total with no date on the report.

    Last snapshot date is 2025-03-31 (A: 130). Last booking date is 2025-04-01
    but that row is empty, so the last booking date WITH a value is 2025-03-10
    (A 100 + B 50 = 150). A model-wide pick would give both measures 130.
    """
    sql = await _source_sql(
        "SELECT closing_snap, closing_book, opening_snap, opening_book "
        "FROM bank GROUP BY ()"
    )
    assert _execute(sql) == [(130, 150, 10, 35)]


@pytest.mark.asyncio
@pytest.mark.parametrize("date_name", list(_DATES))
@pytest.mark.parametrize("grain, key", _GRAINS)
async def test_all_five_behaviours_match_the_reference_at_every_grain(
    date_name, grain, key,
):
    names = [f"{rule}_{date_name}" for rule in RULES]
    sql = await _source_sql(
        f"SELECT {grain}, {', '.join(names)} FROM bank GROUP BY {grain}"
    )
    expected = _reference(ROWS, _DATES[date_name], key)
    width = len(key(ROWS[0]))
    got = {tuple(row[:width]): dict(zip(RULES, row[width:])) for row in _execute(sql)}
    assert set(got) == set(expected)
    for group, values in expected.items():
        for rule, value in values.items():
            assert _close(got[group][rule], value), (group, rule, got[group], values)


@pytest.mark.asyncio
async def test_two_dates_give_different_numbers_in_one_query():
    """Two measures with different default dates sit in one statement, each
    totalled by its own date."""
    sql = await _source_sql(
        "SELECT region, closing_snap, closing_book, high_snap, high_book "
        "FROM bank GROUP BY region"
    )
    assert sorted(_execute(sql)) == [("EU", 130, 150, 190, 190), ("US", 35, 10, 35, 35)]


@pytest.mark.asyncio
async def test_default_date_from_a_user_defined_attribute():
    """effective_date = COALESCE(alt_date, snap_date). Its last date with a
    value is 2025-05-01 (C 30 + D 5); per region EU's is 2025-01-31 (A+B)."""
    total = await _source_sql("SELECT closing_uda FROM bank GROUP BY ()")
    assert 'COALESCE("bal_fact"."alt_date", "bal_fact"."snap_date")' in total
    assert _execute(total) == [(35,)]
    by_region = await _source_sql(
        "SELECT region, closing_uda FROM bank GROUP BY region"
    )
    expected = _reference(
        ROWS, lambda r: r[_ALT] or r[_SNAP], lambda r: (r[_REGION],),
    )
    assert {r[0]: r[1] for r in _execute(by_region)} == {
        group[0]: values["closing"] for group, values in expected.items()
    }


@pytest.mark.asyncio
async def test_default_date_on_a_joined_table_joins_it_at_every_grain():
    """The date lives on the account table. Latest review date is 2024-09-01
    (account B): 50 + 70. The join is added although no field of that table
    is on the report."""
    sql = await _source_sql("SELECT closing_review FROM bank GROUP BY ()")
    assert "acct_dim" in sql
    assert _execute(sql) == [(120,)]
    by_region = await _source_sql(
        "SELECT region, closing_review FROM bank GROUP BY region"
    )
    assert sorted(_execute(by_region)) == [("EU", 120), ("US", 5)]


@pytest.mark.asyncio
async def test_additive_measure_and_explicit_aggregate_are_untouched():
    sql = await _source_sql(
        "SELECT region, flow, SUM(closing_none) AS total FROM bank GROUP BY region"
    )
    assert sorted(_execute(sql)) == [("EU", 470, 470), ("US", 45, 45)]


# ---------------------------------------------------------------------------
# Deployed, not draft
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_deployed_default_date_is_used_not_the_draft_one():
    """The deployed measure works from book_date. A draft edit to snap_date
    that has not been deployed does not change the number."""
    deployed = [_measure("closing", "last_non_empty", date_column=label_id("c-book"))]
    draft = [_measure("closing", "last_non_empty", date_column=label_id("c-snap"))]
    sql = await _source_sql(
        "SELECT closing FROM bank GROUP BY ()", deployed=deployed, draft=draft,
    )
    assert _execute(sql) == [(150,)]


@pytest.mark.asyncio
async def test_a_draft_default_date_does_not_rescue_a_deployed_measure_without_one():
    deployed = [_measure("closing", "last_non_empty")]
    draft = [_measure("closing", "last_non_empty", date_column=label_id("c-snap"))]
    with pytest.raises(SemanticBindingError, match="Default date dimension"):
        await _source_sql(
            "SELECT closing FROM bank GROUP BY ()", deployed=deployed, draft=draft,
        )


# ---------------------------------------------------------------------------
# No default date: refused for all five behaviours, never a substitute number
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("rule_name", list(RULES))
@pytest.mark.parametrize("grain", ["()", "region", "snap_date", "snap_month"])
async def test_no_default_date_is_refused_for_every_behaviour(rule_name, grain):
    """Even with a date on the report, and although the model has several
    time dimensions: no model-wide pick, no plain aggregate over the rows."""
    measure = f"{rule_name}_none"
    select = measure if grain == "()" else f"{grain}, {measure}"
    with pytest.raises(SemanticBindingError) as refused:
        await _source_sql(f"SELECT {select} FROM bank GROUP BY {grain}")
    message = str(refused.value)
    assert measure in message
    assert "Default date dimension" in message
    assert RULES[rule_name] in message


def test_no_behaviour_renders_without_a_date():
    for rule in RULES.values():
        with pytest.raises(SemanticBindingError, match="Default date dimension"):
            _semi_additive_agg(rule, '"t"."bal"', None)


@pytest.mark.asyncio
async def test_default_date_that_cannot_be_joined_is_refused():
    with pytest.raises(SemanticBindingError) as refused:
        await _source_sql("SELECT closing_orphan FROM bank GROUP BY ()")
    assert "closing_orphan" in str(refused.value)
    assert "Default date dimension" in str(refused.value)
    assert "orphan_date" not in str(refused.value)


# ---------------------------------------------------------------------------
# Persona: the date binds over the caller's own surface
# ---------------------------------------------------------------------------


def _persona(dimension_ids):
    return types.SimpleNamespace(
        id=uuid.uuid4(), model_id=label_id("m1"), name="Analyst",
        included_measure_ids=[m.id for m in MEASURES],
        included_dimension_ids=list(dimension_ids),
        included_hierarchy_ids=[], default_filters={},
    )


_ALL_DIMS = [d.id for d in DIMENSIONS]


@pytest.mark.asyncio
async def test_persona_with_the_date_gets_the_same_number():
    sql = await _source_sql(
        "SELECT region, closing_book FROM bank GROUP BY region",
        persona=_persona(_ALL_DIMS),
    )
    assert sorted(_execute(sql)) == [("EU", 150), ("US", 10)]


@pytest.mark.asyncio
@pytest.mark.parametrize("rule_name", list(RULES))
async def test_persona_whose_list_leaves_out_the_date_gets_the_same_number(rule_name):
    """Bug-13076 (constitution 1.3a): the persona's dimension list leaves out
    book_date. A list decides only which dimensions it publishes and withholds
    no column, so the behaviour still works from the date and the persona gets
    the same number as a caller with no persona."""
    persona = _persona([d for d in _ALL_DIMS if d != label_id("d-book")])
    sql = f"SELECT region, {rule_name}_book FROM bank GROUP BY region"
    assert sorted(_execute(await _source_sql(sql, persona=persona))) == sorted(
        _execute(await _source_sql(sql))
    )


@pytest.mark.asyncio
async def test_persona_without_the_date_keeps_its_other_measures():
    persona = _persona([d for d in _ALL_DIMS if d != label_id("d-book")])
    sql = await _source_sql(
        "SELECT region, closing_snap, flow FROM bank GROUP BY region",
        persona=persona,
    )
    assert sorted(_execute(sql)) == [("EU", 130, 470), ("US", 35, 45)]


@pytest.mark.asyncio
async def test_persona_with_a_column_restriction_on_the_date_is_refused():
    """Column security (a restricted data tag on book_date) withholds the
    date from the persona's scoped model, so the behaviour is refused without
    naming the date."""
    with pytest.raises(SemanticBindingError) as refused:
        await _source_sql(
            "SELECT closing_book FROM bank GROUP BY ()",
            persona=_persona(_ALL_DIMS), restricted_columns=[label_id("c-book")],
        )
    message = str(refused.value)
    assert "closing_book" in message and "Default date dimension" in message
    assert "book_date" not in message


@pytest.mark.asyncio
async def test_persona_whose_list_leaves_out_the_attribute_date_gets_the_same_number():
    """Bug-13076: the same for a date that is a user-defined attribute."""
    persona = _persona([d for d in _ALL_DIMS if d != label_id("d-effective")])
    sql = "SELECT closing_uda FROM bank GROUP BY ()"
    assert _execute(await _source_sql(sql, persona=persona)) == _execute(
        await _source_sql(sql)
    )


@pytest.mark.asyncio
async def test_persona_may_still_sum_the_column_explicitly():
    """An explicit aggregate does not use the behaviour, so it needs no date:
    it binds even when column security withholds the date."""
    sql = await _source_sql(
        "SELECT region, SUM(closing_book) AS total FROM bank GROUP BY region",
        persona=_persona(_ALL_DIMS), restricted_columns=[label_id("c-book")],
    )
    assert "book_date" not in sql
    assert sorted(_execute(sql)) == [("EU", 470), ("US", 45)]
