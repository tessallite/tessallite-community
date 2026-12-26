"""A time variant works from its base measure's default date dimension.

Bug-10950, Bug-10951. A variant's date used to be picked in several ways: the
hierarchy's own date first for period variants, the variant row's own column
for window variants, and for rows with neither the finest time field on the
report or a sibling date found by scanning. A model with several dates could
be calculated over a date the modeller did not choose, a date that is a
user-defined attribute was ignored, and a persona whose model does not hold the
date still got a number.

Now there is one date authority. The date is the base measure's default date
dimension (a physical column or a user-defined attribute of type date), read
from the base in the same deployed version. A calendar hierarchy supplies only
period levels, and only when it is built on that date. The date binds over the
caller's persona-scoped model. A variant with no date, a date outside the
caller's model, or a hierarchy built on another date is refused with a message
naming the measure and the setting; no number is returned.

Test escape: fixtures had one date, so every pick agreed. Guard: this file
compiles real queries through parse -> persona surface -> binder -> source SQL
and EXECUTES them (SQLite, with EXTRACT supplied as a function) on a fact with
four dates that order the rows differently. Amounts are powers of two, so a
total names exactly the rows it holds, and every expectation is computed
independently from the rows with the default date. Tier: T3 (wrong numbers,
column security).
"""
from __future__ import annotations

import sqlite3
import types
import uuid
from contextlib import ExitStack
from datetime import date as Date
from unittest.mock import AsyncMock, patch

import pytest
import sqlglot
from sqlglot import exp

from conftest import attach_fixture_deployed_shape
from result_fakes import ScalarResult

from shared.db.models import (
    DataSource,
    HierarchyDefinition,
    HierarchyLevel,
    Join,
    Measure,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
    data_tag_columns,
)
from src.ir.logical_query import MeasureUndefinedAtGrainError, SemanticBindingError
from src.parsing.sql_parser import parse_sql_to_ir
from src.rewrite.query_rewriter import _build_source_sql
from src.security.persona_gate import bind_query_with_persona_surface
from src.semantic.binder import bind_query_to_model
from label_ids import label_id

pytestmark = pytest.mark.unit

# column id -> (table id, column name, type)
_COLUMNS = {
    label_id("c-book"): (label_id("t-fact"), "book_date", "date"),
    label_id("c-order"): (label_id("t-fact"), "order_date", "date"),
    label_id("c-ship"): (label_id("t-fact"), "ship_date", "date"),
    label_id("c-alt"): (label_id("t-fact"), "alt_date", "date"),
    label_id("c-order-year"): (label_id("t-fact"), "order_year", "integer"),
    label_id("c-ship-year"): (label_id("t-fact"), "ship_year", "integer"),
    label_id("c-ship-month"): (label_id("t-fact"), "ship_month", "integer"),
    label_id("c-eff-year"): (label_id("t-fact"), "eff_year", "integer"),
    label_id("c-region"): (label_id("t-fact"), "region", "text"),
    label_id("c-amount"): (label_id("t-fact"), "amount", "numeric"),
    label_id("c-cal-key"): (label_id("t-cal"), "date_key", "date"),
    label_id("c-cal-year"): (label_id("t-cal"), "cal_year", "integer"),
}
_TABLES = {
    label_id("t-fact"): ("main.sales_fact", "sales_fact", "fact"),
    label_id("t-cal"): ("main.cal_dim", "cal_dim", "dim_detail"),
}
_UDA_ID = label_id("u-effective")
_UDA_SQL = "COALESCE(alt_date, ship_date)"

# order_date, ship_date, alt_date, book_date, region, amount.
# The four dates order the rows differently and fall in different months and
# years, so a calculation over the wrong date gives a different number.
ROWS = [
    ("2024-10-05", "2024-11-10", None,         "2023-01-01", "EU", 1),
    ("2024-12-20", "2024-11-25", None,         "2023-02-01", "US", 2),
    ("2024-11-02", "2024-12-03", "2025-02-01", "2023-03-01", "EU", 4),
    ("2025-01-15", "2024-12-30", None,         "2023-04-01", "US", 8),
    ("2024-12-28", "2025-01-02", None,         "2023-05-01", "EU", 16),
    ("2025-03-03", "2025-01-20", "2024-12-15", "2023-06-01", "US", 32),
    ("2025-01-30", "2025-02-11", None,         "2023-07-01", "EU", 64),
    ("2025-02-14", "2025-03-05", None,         "2023-08-01", "US", 128),
    ("2025-02-27", "2025-03-19", None,         "2023-09-01", "EU", 256),
]
_ORDER, _SHIP, _ALT, _BOOK, _REGION, _AMOUNT = range(6)


def _effective(row) -> str:
    return row[_ALT] or row[_SHIP]


def _dim(id_, name, column_id=None, time_grain=None, uda_id=None):
    return types.SimpleNamespace(
        id=id_, model_id=label_id("m1"), name=name, display_name=name,
        source_column_id=column_id, user_defined_attribute_id=uda_id,
        is_time_dim=time_grain is not None, time_grain=time_grain,
    )


def _measure(name, *, date_column=None, date_uda=None, kind=None, base=None,
             n=None, hierarchy=None, stale_date=label_id("c-order")):
    """A base measure, or a time variant of ``base``.

    A variant row deliberately carries a STALE copy of a date (the order
    date) and a stale hierarchy-derived column: neither is read. Its date is
    its base measure's default date dimension.
    """
    return types.SimpleNamespace(
        id=label_id(f"m-{name}"), model_id=label_id("m1"), name=name, display_name=name,
        measure_type="standard", default_agg="sum", is_additive=kind is None,
        source_column_id=label_id("c-amount"), user_defined_attribute_id=None,
        expression=None, calc_agg_mode=None, variant_kind=kind,
        variant_of_measure_id=label_id(f"m-{base}") if base else None, variant_n=n,
        is_invalid=False, invalid_reason=None, semi_additive_behavior=None,
        semi_additive_account_column_id=None, hierarchy_id=hierarchy,
        resolved_date_col_id=label_id("c-book") if kind else None,
        date_dimension_column_id=(stale_date if kind else date_column),
        date_dimension_uda_id=None if kind else date_uda,
        resolved_calendar_id=None, calendar_model_table_id=None,
    )


# ``book_date`` sorts first by name and ``order_date`` is as fine as
# ``ship_date``: a "first" or "finest time field" pick would not choose the
# ship date. ``sales`` deliberately works from it.
DIMENSIONS = [
    _dim(label_id("d-book"), "book_date", label_id("c-book"), "day"),
    _dim(label_id("d-order"), "order_date", label_id("c-order"), "day"),
    _dim(label_id("d-ship"), "ship_date", label_id("c-ship"), "day"),
    _dim(label_id("d-order-year"), "order_year", label_id("c-order-year"), "year"),
    _dim(label_id("d-ship-year"), "ship_year", label_id("c-ship-year"), "year"),
    _dim(label_id("d-ship-month"), "ship_month", label_id("c-ship-month"), "month"),
    _dim(label_id("d-effective"), "effective_date", None, "day", uda_id=_UDA_ID),
    _dim(label_id("d-eff-year"), "eff_year", label_id("c-eff-year"), "year"),
    _dim(label_id("d-cal-year"), "cal_year", label_id("c-cal-year"), "year"),
    _dim(label_id("d-region"), "region", label_id("c-region")),
]

PERIOD_KINDS = [
    "prior_year", "prior_month", "ytd", "qtd", "mtd", "wtd",
    "yoy_growth", "yoy_growth_pct",
]
WINDOW_KINDS = {"lag": None, "trailing_n": 2, "moving_avg_n": 2}

MEASURES = (
    [
        _measure("sales", date_column=label_id("c-ship")),
        _measure("sales_eff", date_uda=_UDA_ID),
        _measure("plain"),
        _measure("by_order", date_column=label_id("c-order")),
    ]
    + [_measure(f"sales_{kind}", kind=kind, base="sales", hierarchy=label_id("h-ship"))
       for kind in PERIOD_KINDS]
    + [_measure(f"sales_{kind}", kind=kind, base="sales", n=n)
       for kind, n in WINDOW_KINDS.items()]
    + [
        # The same figures on a base whose date is a user-defined attribute.
        _measure("eff_prior_year", kind="prior_year", base="sales_eff", hierarchy=label_id("h-eff")),
        _measure("eff_ytd", kind="ytd", base="sales_eff", hierarchy=label_id("h-eff")),
        _measure("eff_lag", kind="lag", base="sales_eff"),
        _measure("eff_trailing", kind="trailing_n", base="sales_eff", n=2),
        # A hierarchy on a calendar table whose date key joins the ship date.
        _measure("cal_prior_year", kind="prior_year", base="sales", hierarchy=label_id("h-cal")),
        # A base with no default date.
        _measure("plain_ytd", kind="ytd", base="plain", hierarchy=label_id("h-ship")),
        _measure("plain_lag", kind="lag", base="plain"),
        # A hierarchy built on another date than the base's default date.
        _measure("order_ytd_on_ship_calendar", kind="ytd", base="by_order", hierarchy=label_id("h-ship")),
    ]
)


def _hierarchy(id_, date_source, source_kind, level_keys):
    return {
        "id": label_id(id_), "name": id_, "dimension_kind": "time",
        "calendar_type": "standard", "fiscal_year_start_month": None,
        "date_config": {"source_attribute_id": date_source,
                        "source_attribute_source": source_kind},
        "levels": [
            {"id": label_id(f"{id_}-{ordinal}"), "ordinal": ordinal, "time_unit": unit,
             "key_attribute_id": key, "key_attribute_source": kind}
            for ordinal, (key, kind, unit) in enumerate(level_keys)
        ],
    }


HIERARCHIES = [
    _hierarchy("h-ship", label_id("c-ship"), "physical_column", [
        (label_id("c-ship-year"), "physical_column", "year"),
        (label_id("c-ship-month"), "physical_column", "month"),
        (label_id("c-ship"), "physical_column", "day"),
    ]),
    _hierarchy("h-order", label_id("c-order"), "physical_column", [
        (label_id("c-order-year"), "physical_column", "year"), (label_id("c-order"), "physical_column", "day"),
    ]),
    _hierarchy("h-eff", _UDA_ID, "user_defined_attribute", [
        (label_id("c-eff-year"), "physical_column", "year"),
        (_UDA_ID, "user_defined_attribute", "day"),
    ]),
    # Its declared date is the calendar's key, which the model joins to the
    # ship date.
    _hierarchy("h-cal", label_id("c-cal-key"), "physical_column", [
        (label_id("c-cal-year"), "physical_column", "year"),
    ]),
]

_JOIN = types.SimpleNamespace(
    id=label_id("j-cal"), model_id=label_id("m1"), left_table_id=label_id("t-fact"), right_table_id=label_id("t-cal"),
    left_column_id=label_id("c-ship"), right_column_id=label_id("c-cal-key"), join_type="left",
    cardinality="many_to_one", population_participation=None,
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

    def first(self):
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
            return _Result([_JOIN])
        if entity is UserDefinedAttribute:
            return _Result([types.SimpleNamespace(
                id=_UDA_ID, model_id=label_id("m1"), table_id=label_id("t-fact"), name="effective_date",
                expression=_UDA_SQL, output_data_type="date",
                validated=True, validation_error=None,
            )])
        if entity in (DataSource, HierarchyDefinition, HierarchyLevel):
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
        hierarchy_rows=HIERARCHIES,
        columns_by_id={
            cid: {"id": cid, "column_name": name, "data_type": dtype}
            for cid, (_tid, name, dtype) in _COLUMNS.items()
        },
    )


async def _source_sql(raw_sql, *, deployed=None, draft=None, persona=None,
                      restricted_columns=None, hierarchies=None):
    shape = _shape(deployed)
    lq = parse_sql_to_ir(raw_sql, str(label_id("m1")), protocol="jdbc")
    db = _FakeDB(draft, restricted_columns)
    model = types.SimpleNamespace(
        id=label_id("m1"), slug="shop", display_name="shop",
        deployed_version_id="v1", project=None,
    )
    with ExitStack() as stack:
        stack.enter_context(patch(
            "src.semantic.binder._load_model", new=AsyncMock(return_value=model),
        ))
        stack.enter_context(patch(
            "src.semantic.binder.resolve_deployed_shape",
            new=AsyncMock(return_value=shape),
        ))
        if persona is None:
            bound = await bind_query_to_model(lq, AsyncMock(), include_hidden=False)
        else:
            bound = await bind_query_with_persona_surface(lq, db, persona=persona)
    surface = bound.persona_date_surface
    await attach_fixture_deployed_shape(bound, db)
    bound.deployed_shape.dimensions = DIMENSIONS
    bound.deployed_shape.measures = shape.measures
    bound.deployed_shape.hierarchy_rows = HIERARCHIES if hierarchies is None else hierarchies
    bound.persona_date_surface = surface
    return await _build_source_sql(bound, db, target_dialect="postgres")


def _extract(unit, value):
    if value is None:
        return None
    day = Date.fromisoformat(str(value)[:10])
    return {
        "YEAR": day.year, "MONTH": day.month, "DAY": day.day,
        "QUARTER": (day.month - 1) // 3 + 1,
        "WEEK": day.isocalendar().week, "ISOYEAR": day.isocalendar().year,
        "ISODOW": day.isoweekday(), "DOW": day.isoweekday() % 7,
        "DOY": day.timetuple().tm_yday,
    }[unit]


def _execute(sql: str):
    """Run the statement on SQLite. Only EXTRACT is supplied as a function;
    windows, grouping and the date expressions are the compiler's own."""
    tree = sqlglot.parse_one(sql, read="postgres")
    for node in list(tree.find_all(exp.Extract)):
        node.replace(exp.Anonymous(this="TEST_EXTRACT", expressions=[
            exp.Literal.string(node.this.name.upper()), node.expression.copy(),
        ]))
    conn = sqlite3.connect(":memory:")
    try:
        conn.create_function("TEST_EXTRACT", 2, _extract)
        conn.execute(
            "CREATE TABLE sales_fact (order_date TEXT, ship_date TEXT, alt_date TEXT, "
            "book_date TEXT, region TEXT, amount NUMERIC, order_year INT, "
            "ship_year INT, ship_month INT, eff_year INT)"
        )
        conn.execute("CREATE TABLE cal_dim (date_key TEXT, cal_year INT)")
        conn.executemany(
            "INSERT INTO sales_fact VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(*row, int(row[_ORDER][:4]), int(row[_SHIP][:4]), int(row[_SHIP][5:7]),
              int(_effective(row)[:4])) for row in ROWS],
        )
        conn.executemany(
            "INSERT INTO cal_dim VALUES (?, ?)",
            sorted({(row[_SHIP], int(row[_SHIP][:4])) for row in ROWS}),
        )
        return conn.execute(tree.sql(dialect="sqlite")).fetchall()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The documented rules, computed independently from the rows.
# ---------------------------------------------------------------------------


def _period_totals(date_of, period_of, partition_of=lambda row: ()):
    """amount totals keyed by (partition, period), the period taken from the
    measure's date."""
    totals: dict = {}
    for row in ROWS:
        key = (partition_of(row), period_of(date_of(row)))
        totals[key] = totals.get(key, 0) + row[_AMOUNT]
    return totals


def _year(value):
    return (int(value[:4]),)


def _month(value):
    return (int(value[:4]), int(value[5:7]))


def _previous_month(period):
    year, month = period
    return (year, month - 1) if month > 1 else (year - 1, 12)


def _previous(period):
    return _previous_month(period) if len(period) == 2 else (period[0] - 1,)


def _expected(kind, totals):
    """The figure for every (partition, period) of ``totals``."""
    out = {}
    for (partition, period), value in totals.items():
        year = period[0]
        same = lambda p: totals.get((partition, p))  # noqa: E731
        if kind in ("lag", "prior_month") or (kind == "prior_year" and len(period) == 1):
            out[(partition, period)] = same(_previous(period))
        elif kind == "prior_year":
            out[(partition, period)] = same((year - 1, *period[1:]))
        elif kind in ("yoy_growth", "yoy_growth_pct"):
            before = same((year - 1, *period[1:]))
            if before is None:
                out[(partition, period)] = None
            elif kind == "yoy_growth":
                out[(partition, period)] = value - before
            else:
                out[(partition, period)] = (value - before) / before
        elif kind == "mtd":
            out[(partition, period)] = value
        elif kind in ("ytd", "qtd"):
            def _in_scope(other):
                if other[0] != year or other > period:
                    return False
                return kind == "ytd" or len(period) == 1 or (
                    (other[1] - 1) // 3 == (period[1] - 1) // 3
                )
            out[(partition, period)] = sum(
                v for (p, other), v in totals.items() if p == partition and _in_scope(other)
            )
        elif kind in ("trailing_n", "moving_avg_n"):
            window = [v for v in (same(_previous(period)), value) if v is not None]
            out[(partition, period)] = (
                sum(window) if kind == "trailing_n" else sum(window) / len(window)
            )
        else:
            raise AssertionError(kind)
    return out


def _close(actual, expected):
    if expected is None or actual is None:
        return actual is None and expected is None
    return actual == pytest.approx(expected)


def _assert_rows(rows, expected, width):
    """``rows`` are (period columns..., value); ``expected`` is keyed by
    ((), period)."""
    actual = {tuple(row[:width]): row[width] for row in rows}
    wanted = {period: value for (_partition, period), value in expected.items()}
    assert actual.keys() == wanted.keys(), (sorted(actual), sorted(wanted))
    for period, value in wanted.items():
        assert _close(actual[period], value), (period, actual[period], value)


_SHIP_BY_YEAR = _period_totals(lambda r: r[_SHIP], _year)
_SHIP_BY_MONTH = _period_totals(lambda r: r[_SHIP], _month)
_ORDER_BY_YEAR = _period_totals(lambda r: r[_ORDER], _year)


def test_the_fixture_dates_really_disagree():
    """A calculation over the order date cannot pass for one over the ship
    date: the yearly and monthly totals differ."""
    assert _SHIP_BY_YEAR == {((), (2024,)): 15, ((), (2025,)): 496}
    assert _ORDER_BY_YEAR == {((), (2024,)): 23, ((), (2025,)): 488}
    assert _SHIP_BY_MONTH != _period_totals(lambda r: r[_ORDER], _month)
    assert _period_totals(_effective, _year) == {((), (2024,)): 43, ((), (2025,)): 468}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    ["prior_year", "ytd", "yoy_growth", "yoy_growth_pct", "lag", "trailing_n", "moving_avg_n"],
)
async def test_every_variant_kind_by_year_uses_the_base_default_date(kind):
    sql = await _source_sql(
        f"SELECT ship_year, sales_{kind} FROM shop GROUP BY ship_year"
    )
    assert '"ship_date"' in sql
    for other in ("order_date", "book_date", "alt_date"):
        assert other not in sql, f"{kind} read {other}: {sql}"
    _assert_rows(_execute(sql), _expected(kind, _SHIP_BY_YEAR), 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    ["prior_month", "ytd", "mtd", "lag", "trailing_n", "moving_avg_n", "prior_year"],
)
async def test_every_variant_kind_by_month_uses_the_base_default_date(kind):
    """The report's finest period is the month of the SHIP date. The model's
    finest time fields (the day-grain order and book dates) take no part."""
    sql = await _source_sql(
        f"SELECT ship_year, ship_month, sales_{kind} FROM shop "
        "GROUP BY ship_year, ship_month"
    )
    for other in ("order_date", "book_date", "alt_date"):
        assert other not in sql, f"{kind} read {other}: {sql}"
    _assert_rows(_execute(sql), _expected(kind, _SHIP_BY_MONTH), 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("statement", [
    "SELECT ship_year, ship_month, sales_qtd FROM shop GROUP BY ship_year, ship_month",
    "SELECT ship_date, sales_wtd FROM shop GROUP BY ship_date",
])
async def test_a_kind_whose_level_the_hierarchy_does_not_have_has_no_value(statement):
    """Bug-11016: the ship hierarchy has a year, a month and a day. "Quarter to
    date" and "week to date" refer to a quarter and a week level, which it does
    not have; no quarter or week is worked out from the date."""
    with pytest.raises(MeasureUndefinedAtGrainError):
        await _source_sql(statement)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("measure", "kind"),
    [("eff_prior_year", "prior_year"), ("eff_ytd", "ytd"),
     ("eff_lag", "lag"), ("eff_trailing", "trailing_n")],
)
async def test_a_default_date_that_is_a_user_defined_attribute_drives_the_variant(
    measure, kind,
):
    """Bug-10951: the attribute's expression is inlined as the variant's date,
    for period and window variants alike."""
    sql = await _source_sql(f"SELECT eff_year, {measure} FROM shop GROUP BY eff_year")
    assert "COALESCE(" in sql and "alt_date" in sql
    _assert_rows(_execute(sql), _expected(kind, _period_totals(_effective, _year)), 1)


@pytest.mark.asyncio
async def test_a_hierarchy_on_a_joined_calendar_table_supplies_the_periods():
    """The hierarchy's declared date is the calendar's key; the model joins
    that key to the ship date, so its year level is a period of the variant."""
    sql = await _source_sql("SELECT cal_year, cal_prior_year FROM shop GROUP BY cal_year")
    _assert_rows(_execute(sql), _expected("prior_year", _SHIP_BY_YEAR), 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["prior_year", "ytd", "lag", "trailing_n"])
async def test_another_date_on_the_report_only_groups(kind):
    """The order year is a period of another date. Beside the variant's own
    period it is a grouping: the figure is calculated within each order year,
    over the ship date."""
    sql = await _source_sql(
        f"SELECT ship_year, order_year, sales_{kind} FROM shop "
        "GROUP BY ship_year, order_year"
    )
    totals = _period_totals(
        lambda r: r[_SHIP], _year, partition_of=lambda r: int(r[_ORDER][:4]),
    )
    expected = _expected(kind, totals)
    actual = {(row[1], (row[0],)): row[2] for row in _execute(sql)}
    assert actual.keys() == expected.keys()
    for key, value in expected.items():
        assert _close(actual[key], value), (key, actual[key], value)
    # The grouping changed the answer: it is not the ungrouped figure.
    assert expected != _expected(kind, _SHIP_BY_YEAR)


@pytest.mark.asyncio
@pytest.mark.parametrize("measure", ["sales_prior_year", "sales_ytd", "sales_lag"])
@pytest.mark.parametrize("grouping", ["order_year", "order_date", "book_date"])
async def test_a_period_of_another_date_is_never_the_variants_period(measure, grouping):
    """Grouped only by another date there is no period of the variant's own
    date: the typed "no value at this grain" outcome, not a number calculated
    over the report's date."""
    with pytest.raises(MeasureUndefinedAtGrainError) as outcome:
        await _source_sql(f"SELECT {grouping}, {measure} FROM shop GROUP BY {grouping}")
    assert list(outcome.value.measures) == [measure]
    assert grouping in str(outcome.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("measure", ["sales_prior_year", "sales_ytd", "sales_lag"])
@pytest.mark.parametrize("statement", [
    "SELECT {m} FROM shop GROUP BY ()",
    "SELECT region, {m} FROM shop GROUP BY region",
])
async def test_no_period_on_the_report_is_the_typed_outcome(measure, statement):
    """Bug-10945 stays as built: a variant with a date but no period on the
    report has no value at that grain."""
    with pytest.raises(MeasureUndefinedAtGrainError) as outcome:
        await _source_sql(statement.format(m=measure))
    assert list(outcome.value.measures) == [measure]


# ---------------------------------------------------------------------------
# Refusals: no date, a hierarchy on another date
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("measure", ["plain_ytd", "plain_lag"])
@pytest.mark.parametrize("statement", [
    "SELECT ship_year, {m} FROM shop GROUP BY ship_year",
    "SELECT ship_date, {m} FROM shop GROUP BY ship_date",
    "SELECT region, {m} FROM shop GROUP BY region",
    "SELECT {m} FROM shop GROUP BY ()",
])
async def test_a_variant_whose_base_has_no_default_date_is_refused(measure, statement):
    """No date is guessed from the report, the hierarchy or the model, and
    the refusal is not the "no value at this grain" outcome: a client must
    not show an empty cell for a measure that cannot be calculated at all."""
    with pytest.raises(SemanticBindingError) as refused:
        await _source_sql(statement.format(m=measure))
    assert not isinstance(refused.value, MeasureUndefinedAtGrainError)
    message = str(refused.value)
    assert measure in message and "'plain'" in message
    assert "Default date dimension" in message and "not set" in message


@pytest.mark.asyncio
async def test_a_variant_follows_the_hierarchy_on_the_report_not_one_named_on_its_row():
    """Bug-11016: the variant row names the ship calendar; its base works from
    the order date. The row's hierarchy is not read: by the order year the
    figure is calculated on the order date's own hierarchy, and the ship year
    is another date's period."""
    sql = await _source_sql(
        "SELECT order_year, order_ytd_on_ship_calendar FROM shop GROUP BY order_year"
    )
    _assert_rows(_execute(sql), _expected("ytd", _ORDER_BY_YEAR), 1)
    with pytest.raises(MeasureUndefinedAtGrainError, match="different date"):
        await _source_sql(
            "SELECT ship_year, order_ytd_on_ship_calendar FROM shop GROUP BY ship_year"
        )


@pytest.mark.asyncio
async def test_a_calendar_that_is_not_joined_to_the_date_is_not_its_hierarchy():
    """Without the declared join, a hierarchy on the calendar's key is a
    hierarchy on another date: its year is not a period of the figure."""
    with patch.object(_JOIN, "right_column_id", label_id("c-cal-year")):
        with pytest.raises(MeasureUndefinedAtGrainError, match="different date"):
            await _source_sql(
                "SELECT cal_year, cal_prior_year FROM shop GROUP BY cal_year"
            )


# ---------------------------------------------------------------------------
# Deployed versus draft; the base is the authority, not the variant row
# ---------------------------------------------------------------------------


def _with_base_date(column_id):
    return [
        types.SimpleNamespace(**{**vars(m), "date_dimension_column_id": column_id})
        if m.name == "sales" else m
        for m in MEASURES
    ]


@pytest.mark.asyncio
async def test_a_draft_change_of_the_base_date_does_not_change_deployed_numbers():
    sql = await _source_sql(
        "SELECT ship_year, sales_prior_year FROM shop GROUP BY ship_year",
        draft=_with_base_date(label_id("c-order")),
    )
    assert "order_date" not in sql
    _assert_rows(_execute(sql), _expected("prior_year", _SHIP_BY_YEAR), 1)


@pytest.mark.asyncio
async def test_deploying_another_base_date_moves_every_variant_to_it():
    """The deployed base now works from the order date. Its variants follow
    without any change to their own rows; the ship year is then another
    date's period and the ship calendar another date's hierarchy."""
    deployed = _with_base_date(label_id("c-order"))
    sql = await _source_sql(
        "SELECT order_year, sales_lag FROM shop GROUP BY order_year", deployed=deployed,
    )
    assert "ship_date" not in sql
    _assert_rows(_execute(sql), _expected("lag", _ORDER_BY_YEAR), 1)
    with pytest.raises(MeasureUndefinedAtGrainError, match="different date"):
        await _source_sql(
            "SELECT ship_year, sales_prior_year FROM shop GROUP BY ship_year",
            deployed=deployed,
        )


@pytest.mark.asyncio
async def test_the_variant_rows_own_date_copy_is_not_read():
    """Every fixture variant carries the order date and the book date on its
    own row; a variant whose copy is empty gives the same statement."""
    stale = await _source_sql("SELECT ship_year, sales_ytd FROM shop GROUP BY ship_year")
    emptied = [
        types.SimpleNamespace(**{
            **vars(m), "date_dimension_column_id": None, "resolved_date_col_id": None,
        }) if m.name == "sales_ytd" else m
        for m in MEASURES
    ]
    assert await _source_sql(
        "SELECT ship_year, sales_ytd FROM shop GROUP BY ship_year", deployed=emptied,
    ) == stale


# ---------------------------------------------------------------------------
# Persona: the date binds over the caller's own model (Bug-10950)
# ---------------------------------------------------------------------------


def _persona(dimension_ids):
    return types.SimpleNamespace(
        id=uuid.uuid4(), model_id=label_id("m1"), name="Analyst",
        included_measure_ids=[m.id for m in MEASURES],
        included_dimension_ids=list(dimension_ids),
        included_hierarchy_ids=[], default_filters={},
    )


_ALL_DIMS = [d.id for d in DIMENSIONS]
_PERSONA_KINDS = ["prior_year", "ytd", "yoy_growth", "lag", "trailing_n", "moving_avg_n"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", _PERSONA_KINDS)
async def test_a_persona_with_the_date_gets_the_same_number(kind):
    sql = await _source_sql(
        f"SELECT ship_year, sales_{kind} FROM shop GROUP BY ship_year",
        persona=_persona(_ALL_DIMS),
    )
    _assert_rows(_execute(sql), _expected(kind, _SHIP_BY_YEAR), 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", _PERSONA_KINDS)
async def test_a_persona_whose_list_leaves_out_the_date_gets_the_same_number(kind):
    """Bug-13076 (constitution 1.3a): the persona's dimension list leaves out
    the ship date. A list decides only which dimensions it publishes and
    withholds no column, so the variant still works from the date and the
    persona gets the same number as a caller with every dimension."""
    persona = _persona([d for d in _ALL_DIMS if d != label_id("d-ship")])
    sql = await _source_sql(
        f"SELECT ship_year, sales_{kind} FROM shop GROUP BY ship_year", persona=persona,
    )
    _assert_rows(_execute(sql), _expected(kind, _SHIP_BY_YEAR), 1)


@pytest.mark.asyncio
async def test_a_persona_without_the_date_keeps_the_base_measure_and_other_variants():
    """A list that leaves out one date changes nothing for the base measure or
    for a variant that works from another date."""
    persona = _persona([d for d in _ALL_DIMS if d != label_id("d-ship")])
    sql = await _source_sql(
        "SELECT ship_year, sales FROM shop GROUP BY ship_year", persona=persona,
    )
    assert sorted(_execute(sql)) == [(2024, 15), (2025, 496)]
    sql = await _source_sql(
        "SELECT eff_year, eff_prior_year FROM shop GROUP BY eff_year", persona=persona,
    )
    _assert_rows(
        _execute(sql), _expected("prior_year", _period_totals(_effective, _year)), 1,
    )


@pytest.mark.asyncio
async def test_a_column_restriction_on_the_date_refuses_the_variant():
    """Column security (a restricted data tag on ship_date) removes the date
    from the persona's model the same way."""
    with pytest.raises(SemanticBindingError) as refused:
        await _source_sql(
            "SELECT ship_year, sales_prior_year FROM shop GROUP BY ship_year",
            persona=_persona(_ALL_DIMS), restricted_columns=[label_id("c-ship")],
        )
    message = str(refused.value)
    assert "sales_prior_year" in message and "Default date dimension" in message
    assert "ship_date" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("measure", ["eff_prior_year", "eff_lag"])
async def test_a_persona_whose_list_leaves_out_the_attribute_date_gets_the_same_number(measure):
    """Bug-13076: the same for a date that is a user-defined attribute."""
    persona = _persona([d for d in _ALL_DIMS if d != label_id("d-effective")])
    sql = f"SELECT eff_year, {measure} FROM shop GROUP BY eff_year"
    assert sorted(_execute(await _source_sql(sql, persona=persona))) == sorted(
        _execute(await _source_sql(sql))
    )
