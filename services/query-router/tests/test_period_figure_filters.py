"""Period figures keep the earlier rows they need, then show the asked period."""
from types import SimpleNamespace

import pytest


from src.ir.logical_query import LogicalFilter, LogicalQuery
from src.rewrite.calendar_support import _semi_additive_agg
from src.rewrite.source_sql import (
    _assemble_period_answer,
    _lift_period_figure_filters,
    _wrap_period_answer,
)
from src.rewrite.variant_date import resolve_variant_axes
from label_ids import label_id


def test_alternate_axis_requires_the_authored_date_identity():
    """Bug-10712: shared labels/types alone cannot establish a period axis."""
    measure = SimpleNamespace(
        name="amount_ytd", hierarchy_id="figure", variant_kind="ytd",
        variant_of_measure_id=None, date_dimension_column_id="date-a",
        date_dimension_uda_id=None,
    )
    rows = [
        {"id": "figure", "calendar_type": None},
        {"id": "compatible", "calendar_type": "standard", "dimension_kind": "time",
         "date_config": {"source_attribute_source": "physical_column", "source_attribute_id": "date-a"}},
        {"id": label_id("other-date"), "calendar_type": "standard", "dimension_kind": "time",
         "date_config": {"source_attribute_source": "physical_column", "source_attribute_id": "date-b"}},
        {"id": "fiscal", "calendar_type": "fiscal", "fiscal_year_start_month": 4, "dimension_kind": "time",
         "date_config": {"source_attribute_source": "physical_column", "source_attribute_id": "date-a"}},
        {"id": "unproven-source", "calendar_type": "standard", "dimension_kind": "time",
         "date_config": {"source_attribute_source": "user_defined_attribute", "source_attribute_id": "date-a"}},
    ]
    bound = SimpleNamespace(
        resolved_measures=[measure], persona_date_surface=frozenset({"date-a"}),
    )
    axis = resolve_variant_axes(bound, {}, hierarchy_rows=rows, joins=[])[measure.name]
    axis.require()
    # Both ordinary and fiscal hierarchies on the declared date supply periods.
    # Matching labels or an attribute id of a different source kind do not.
    assert axis.hierarchy_ids == {"compatible", "fiscal"}


def _query(measures, dimensions, filters):
    logical = LogicalQuery(
        model_id="m",
        protocol="jdbc",
        raw_query="SELECT 1",
        requested_measures=[m.name for m in measures],
        requested_dimensions=[d.name for d in dimensions],
        filters=filters,
        grain=[d.name for d in dimensions],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="x",
    )
    bound = SimpleNamespace(
        logical_query=logical,
        resolved_measures=measures,
        resolved_dimensions=dimensions,
        resolved_filters=filters,
    )
    _declare_figure_dates(bound)
    return bound


_DATE = label_id("col-date")


def _time_hierarchy(identity, date_column, calendar="standard", fiscal_start=None, levels=()):
    """``levels``: (key column id, declared unit), top level first."""
    return {
        "id": label_id(identity), "name": str(identity), "dimension_kind": "time",
        "calendar_type": calendar, "fiscal_year_start_month": fiscal_start,
        "date_config": {"source_attribute_id": date_column,
                        "source_attribute_source": "physical_column"},
        "levels": [
            {"id": label_id(f"{identity}-{ordinal}"), "ordinal": ordinal, "name": unit,
             "time_unit": unit, "key_attribute_id": key,
             "key_attribute_source": "physical_column"}
            for ordinal, (key, unit) in enumerate(levels)
        ],
    }


# The sale calendar: the year and month columns of the fact, then the date.
_SALE_LEVELS = ((label_id("col-3"), "year"), (label_id("col-4"), "month"), (label_id("col-2"), "day"))


def _declare_figure_dates(bound):
    """Declare what a deployed model always states about a period figure.

    Bug-10950 / Bug-10951: a figure's date is its base measure's default date
    dimension, and a time field is its period only when it is that date or a
    level of a hierarchy built on it. These small fixtures name a figure, its
    hierarchy and its time fields; this states the rest once:

    * a figure without a default date gets one (its ``resolved_date_col_id``
      when the fixture names one, so the same column stays its date);
    * a figure's own hierarchy is built on that date; any other hierarchy a
      time field names is built on another date;
    * a time field that names no hierarchy and no column is the date itself.
    """
    figures = [m for m in bound.resolved_measures if getattr(m, "variant_kind", None)]
    rows = {}
    for figure in figures:
        if not hasattr(figure, "date_dimension_column_id"):
            figure.date_dimension_column_id = (
                getattr(figure, "resolved_date_col_id", None) or _DATE
            )
        for name in ("variant_of_measure_id", "date_dimension_uda_id", "hierarchy_id"):
            if not hasattr(figure, name):
                setattr(figure, name, None)
        if figure.hierarchy_id is not None:
            rows.setdefault(
                figure.hierarchy_id,
                _time_hierarchy(figure.hierarchy_id, figure.date_dimension_column_id),
            )
    for dimension in bound.resolved_dimensions:
        if not getattr(dimension, "is_time_dim", False):
            continue
        hierarchy = getattr(dimension, "hierarchy_id", None)
        if hierarchy is not None:
            rows.setdefault(hierarchy, _time_hierarchy(hierarchy, label_id(f"other-date-{hierarchy}")))
        elif figures and getattr(dimension, "source_column_id", None) is None and getattr(
            dimension, "user_defined_attribute_id", None,
        ) is None:
            dimension.source_column_id = figures[0].date_dimension_column_id
    bound.deployed_shape = SimpleNamespace(
        hierarchy_rows=list(rows.values()), join_rows=[], measures=[], columns_by_id={},
    )


def test_prior_year_lifts_the_selected_month_and_keeps_country_on_the_scan():
    year = SimpleNamespace(name="year", is_time_dim=True, time_grain="year")
    country = SimpleNamespace(name="country", is_time_dim=False, time_grain=None)
    measure = SimpleNamespace(name="amount_prior_year", variant_kind="prior_year")
    filters = [
        LogicalFilter("year", "eq", 2026),
        LogicalFilter("country", "eq", "GB"),
    ]
    bound = _query([measure], [year], filters)
    inner, outer = _lift_period_figure_filters(
        bound, {"year": year, "country": country},
    )
    assert [item.dimension_name for item in outer] == ["year"]
    assert [item.dimension_name for item in inner] == ["country"]


def test_persona_year_stays_on_the_persona_query():
    """Bug-10696. The figure runs on the persona's rows. The asked period
    is the outer filter. A persona year restriction is not lifted."""
    year = SimpleNamespace(name="year", is_time_dim=True, time_grain="year")
    measure = SimpleNamespace(name="amount_prior_year", variant_kind="prior_year")
    question = LogicalFilter("year", "eq", 2026)
    persona = LogicalFilter("year", "eq", 2026, mandatory=True)
    bound = _query([measure], [year], [question, persona])
    inner, outer = _lift_period_figure_filters(bound, {"year": year})
    assert outer == [question]
    assert inner == [persona]


def test_persona_year_alone_is_not_lifted():
    year = SimpleNamespace(name="year", is_time_dim=True, time_grain="year")
    measure = SimpleNamespace(name="amount_prior_year", variant_kind="prior_year")
    persona = LogicalFilter("year", "eq", 2024, mandatory=True)
    bound = _query([measure], [year], [persona])
    inner, outer = _lift_period_figure_filters(bound, {"year": year})
    assert outer == []
    assert inner == [persona]


def test_ordinary_sum_does_not_lift_a_time_filter():
    year = SimpleNamespace(name="year", is_time_dim=True, time_grain="year")
    measure = SimpleNamespace(name="amount", variant_kind=None)
    filters = [LogicalFilter("year", "eq", 2026)]
    bound = _query([measure], [year], filters)
    inner, outer = _lift_period_figure_filters(bound, {"year": year})
    assert outer == []
    assert inner == filters


@pytest.mark.parametrize("kind", ["pct_change", "cagr", "lead"])
def test_retained_executable_variants_keep_comparison_context(kind):
    """Bug-10831: historical and future comparison context share this owner."""
    month = SimpleNamespace(name="month", is_time_dim=True, time_grain="month")
    measure = SimpleNamespace(name="comparison", variant_kind=kind)
    answer = LogicalFilter("month", "eq", 7)
    mandatory = LogicalFilter("month", "gte", 6, mandatory=True)
    bound = _query([measure], [month], [answer, mandatory])
    inner, outer = _lift_period_figure_filters(bound, {"month": month})
    assert inner == [mandatory]
    assert outer == [answer]


def test_wrap_applies_the_period_after_the_figure():
    sql = _wrap_period_answer(
        'SELECT "year", prior FROM t GROUP BY "year"',
        [LogicalFilter("year", "eq", 2026)],
        {"year": "INTEGER"},
        "postgres",
    )
    assert sql.startswith("SELECT * FROM (")
    assert "prior FROM t" in sql
    assert 'WHERE "year" = 2026' in sql or "WHERE" in sql and "2026" in sql


def test_sort_and_limit_stay_outside_the_asked_period():
    sql = _assemble_period_answer(
        'SELECT "year", prior FROM t GROUP BY "year"',
        [LogicalFilter("year", "eq", 2026)],
        {"year": "INTEGER"},
        "postgres",
        'ORDER BY "year"',
        10,
        None,
    )
    where_at = sql.upper().find(" WHERE ")
    order_at = sql.upper().find("ORDER BY")
    limit_at = sql.upper().find("LIMIT")
    assert 0 <= where_at < order_at < limit_at
    assert "ORDER BY" not in sql[:where_at]


def test_balance_step_runs_on_the_inner_query():
    flat = (
        "SELECT "
        + _semi_additive_agg("last_non_empty", '"f"."bal"', '"f"."d"')
        + ' AS "closing", "f"."year" AS "year"'
        + ' FROM "main"."bal_fact" AS "f" GROUP BY "f"."year"'
    )
    sql = _assemble_period_answer(
        flat,
        [LogicalFilter("year", "eq", 2026)],
        {"year": "INTEGER"},
        "postgres",
        'ORDER BY "year"',
        None,
        None,
    )
    inner, _, outer = sql.partition("WHERE")
    assert "tessallite_sa" in inner
    assert "ORDER BY" not in inner
    assert 'ORDER BY "year"' in outer


def _raw_where_query(measures, dimensions, raw_query):
    bound = _query(measures, dimensions, [])
    bound.logical_query.raw_query = raw_query
    bound.logical_query.has_unresolvable_where = True
    return bound


def test_period_written_as_or_is_refused():
    """Bug-10712. The OR stays on the inner scan as written, so year to
    date for October 2025 would miss January to September 2025."""
    import pytest
    from src.ir.logical_query import SemanticBindingError

    year = SimpleNamespace(name="year", is_time_dim=True, time_grain="year", hierarchy_id=label_id("h-period"))
    month = SimpleNamespace(name="month", is_time_dim=True, time_grain="month", hierarchy_id=label_id("h-period"))
    measure = SimpleNamespace(name="amount_ytd", variant_kind="ytd", hierarchy_id=label_id("h-period"))
    bound = _raw_where_query(
        [measure], [year, month],
        "SELECT year, month, amount_ytd FROM m WHERE (Year = 2025 AND month >= 10) "
        "OR (year = 2026 AND month <= 10) GROUP BY year, month",
    )
    with pytest.raises(SemanticBindingError, match="Group the answer by the period"):
        _lift_period_figure_filters(bound, {"year": year, "month": month})


# ---------------------------------------------------------------------------
# Known answers through the real source rewriter.
# ---------------------------------------------------------------------------

# One sale per month. Year to date for 2025 is 10, 30, 70; the same months of
# the prior year are 1, 2, 4.
_SALES = [
    ("2024-01-15", 2024, 1, 1.0), ("2024-02-15", 2024, 2, 2.0),
    ("2024-03-15", 2024, 3, 4.0), ("2024-12-15", 2024, 12, 5.0),
    ("2025-01-15", 2025, 1, 10.0), ("2025-02-15", 2025, 2, 20.0),
    ("2025-03-15", 2025, 3, 40.0),
    ("2026-01-15", 2026, 1, 100.0),
]


def _sales_db(calendars=None):
    """``calendars`` maps a hierarchy id to its (calendar type, fiscal start)."""
    from unittest.mock import AsyncMock, MagicMock

    calendars = calendars or {}

    columns = [
        SimpleNamespace(id=label_id("col-1"), column_name="amount", model_table_id=label_id("tbl-1"), data_type="numeric"),
        SimpleNamespace(id=label_id("col-2"), column_name="business_date", model_table_id=label_id("tbl-1"), data_type="date"),
        SimpleNamespace(id=label_id("col-3"), column_name="year_num", model_table_id=label_id("tbl-1"), data_type="integer"),
        SimpleNamespace(id=label_id("col-4"), column_name="month_num", model_table_id=label_id("tbl-1"), data_type="integer"),
        SimpleNamespace(id=label_id("col-5"), column_name="cohort_num", model_table_id=label_id("tbl-1"), data_type="integer"),
        SimpleNamespace(id=label_id("calendar-date-key"), column_name="date_key", model_table_id=label_id("tbl-cal"), data_type="date"),
    ]
    table = SimpleNamespace(
        id=label_id("tbl-1"), physical_name="demo_data.sales", alias="base",
        table_type="fact", source_id=label_id("src-1"),
    )
    calendar_table = SimpleNamespace(
        id=label_id("tbl-cal"), physical_name="demo_data.calendar", alias="cal_dim",
        table_type="dim_detail", source_id=label_id("src-1"),
    )
    # The model joins the calendar's date key to the sale date: that join is
    # what makes a hierarchy on the calendar a hierarchy on the sale date.
    calendar_join = SimpleNamespace(
        id=label_id("join-cal"), model_id=label_id("m-1"), left_table_id=label_id("tbl-1"), right_table_id=label_id("tbl-cal"),
        left_column_id=label_id("col-2"), right_column_id=label_id("calendar-date-key"),
        join_type="left", cardinality="many_to_one", population_participation=None,
    )

    async def execute(stmt):
        text = str(stmt).lower()
        result = MagicMock()
        if "hierarchy_definitions" in text:
            asked = {str(value) for value in stmt.compile().params.values()}
            rules = next(
                (rule for hierarchy, rule in calendars.items() if hierarchy in asked),
                ("standard", None),
            )
            result.first.return_value = rules
            result.all.return_value = [rules]
        elif "model_column" in text:
            result.scalars.return_value.all.return_value = columns
        elif "model_table" in text:
            result.scalars.return_value.all.return_value = [table, calendar_table]
        elif "from joins" in text:
            result.scalars.return_value.all.return_value = [calendar_join]
        else:
            result.scalars.return_value.all.return_value = []
            result.scalar_one_or_none.return_value = None
            result.all.return_value = []
            result.first.return_value = None
        return result

    async def get(_entity, key, *args, **kwargs):
        return next((column for column in columns if column.id == key), columns[1])

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=execute)
    db.get = AsyncMock(side_effect=get)
    return db


async def _sales_answer(kind, raw, grain, filters, *, calendars=None, hierarchy_rows=None):
    """Run a question about the sales model and return the rows it answers."""
    import sqlite3

    import sqlglot
    from sqlglot import exp

    from conftest import attach_fixture_deployed_shape
    from src.ir.logical_query import BoundQuery
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source

    def _time(name, column, time_grain, hierarchy=label_id("h-sale")):
        return SimpleNamespace(
            id="dim-" + name, name=name, source_column_id=column,
            user_defined_attribute_id=None, calc_expression=None,
            dimension_kind="time", is_time_dim=True, time_grain=time_grain,
            hierarchy_id=hierarchy,
        )

    def _measure(name, variant_kind):
        return SimpleNamespace(
            id="meas-" + name, name=name, default_agg="sum", is_additive=True,
            measure_type="standard", expression=None, calc_agg_mode=None,
            semi_additive_behavior=None, variant_kind=variant_kind, variant_n=None,
            source_column_id=label_id("col-1"), user_defined_attribute_id=None,
            calendar_model_table_id=None, resolved_calendar_id=None,
            resolved_date_col_id=label_id("col-2") if variant_kind else None,
            hierarchy_id=label_id("h-sale") if variant_kind else None,
            # The figure's date: its (own) default date dimension.
            variant_of_measure_id=None,
            date_dimension_column_id=label_id("col-2") if variant_kind else None,
            date_dimension_uda_id=None,
        )

    dims = {
        "business_date": _time("business_date", label_id("col-2"), "day"),
        "year": _time("year", label_id("col-3"), "year"),
        "month": _time("month", label_id("col-4"), "month"),
        # A time field of another calendar: a cohort, never the figure's period.
        "cohort_year": _time("cohort_year", label_id("col-5"), "year", label_id("h-cohort")),
        # The year level of a second hierarchy (year, quarter) on the sale date.
        "quarter_year": _time("quarter_year", label_id("col-3"), "year", label_id("h-quarter")),
    }
    bound = BoundQuery(
        logical_query=parse_sql_to_ir(raw, str(label_id("m-1"))),
        model=SimpleNamespace(
            id=label_id("m-1"), slug="sales", display_name="Sales", deployed_version_id="v1",
        ),
        resolved_measures=[_measure("amount_figure", kind)],
        resolved_dimensions=[dims[name] for name in grain],
        resolved_filters=list(filters),
        resolved_dimensions_by_name=dict(dims),
        resolved_filter_dimensions_by_name=dict(dims),
    )
    db = _sales_db(calendars)
    await attach_fixture_deployed_shape(bound, db)
    # The base measure is part of the deployed model; a sort may name it.
    bound.deployed_shape.measures = [_measure("amount", None)]
    # The figure's hierarchy is built on the sale date; the cohort hierarchy
    # on another date. Calendar rules follow ``calendars``.
    rules = calendars or {}
    bound.deployed_shape.hierarchy_rows = hierarchy_rows if hierarchy_rows is not None else [
        _time_hierarchy(label_id("h-sale"), label_id("col-2"), *rules.get(label_id("h-sale"), ("standard", None)),
                        levels=_SALE_LEVELS),
        _time_hierarchy(label_id("h-cohort"), label_id("col-6"), *rules.get(label_id("h-cohort"), ("standard", None))),
    ]
    sql = await rewrite_for_source(bound, db)

    tree = sqlglot.parse_one(sql, read="postgres")
    for table in list(tree.find_all(exp.Table)):
        table.set("db", None)
    for extract in list(tree.find_all(exp.Extract)):
        fmt = {"YEAR": "%Y", "MONTH": "%m", "DAY": "%d"}[extract.this.name.upper()]
        extract.replace(exp.Cast(
            this=exp.Anonymous(this="STRFTIME", expressions=[
                exp.Literal.string(fmt), extract.expression.copy(),
            ]),
            to=exp.DataType.build("INTEGER"),
        ))
    with sqlite3.connect(":memory:") as connection:
        connection.execute(
            "CREATE TABLE sales (business_date TEXT, year_num INTEGER, "
            "month_num INTEGER, amount REAL, cohort_num INTEGER DEFAULT 1990)"
        )
        connection.executemany(
            "INSERT INTO sales (business_date, year_num, month_num, amount) "
            "VALUES (?, ?, ?, ?)", _SALES,
        )
        from period_test_hierarchy import settled

        return settled(connection.execute(tree.sql(dialect="sqlite")))[1]


@pytest.mark.parametrize("kind, expected", [
    ("ytd", [(1, 10.0), (2, 30.0), (3, 70.0)]),
    ("prior_year", [(1, 1.0), (2, 2.0), (3, 4.0)]),
])
async def test_year_filter_with_months_on_rows_answers(kind, expected):
    """Bug-10847: the year is a filter and is not grouped. The figure is
    still calculated over every year, then the asked year is shown."""
    rows = await _sales_answer(
        kind,
        "SELECT month, amount_figure FROM sales WHERE year = 2025 GROUP BY month",
        ["month"], [LogicalFilter("year", "eq", 2025)],
    )
    assert sorted(rows) == expected


async def test_month_filter_with_years_on_rows_answers():
    """Year to date as of February, for each year."""
    rows = await _sales_answer(
        "ytd",
        "SELECT year, amount_figure FROM sales WHERE month = 2 GROUP BY year",
        ["year"], [LogicalFilter("month", "eq", 2)],
    )
    assert sorted(rows) == [(2024, 3.0), (2025, 30.0)]


async def test_grouped_period_filter_that_is_not_selected_answers():
    """The filtered date is grouped but not shown; the value is that date's."""
    rows = await _sales_answer(
        "ytd",
        "SELECT SUM(amount_figure) AS ytd FROM sales "
        "WHERE business_date = '2025-02-15' GROUP BY business_date",
        ["business_date"], [LogicalFilter("business_date", "eq", "2025-02-15")],
    )
    assert rows == [(30.0,)]


@pytest.mark.parametrize("kind, expected", [
    # To date at the last chosen member: the month of 2025; December exists
    # in 2024 only, and its year to date is the whole of 2024.
    ("ytd", [(1, 10.0), (2, 30.0), (3, 70.0), (12, 12.0)]),
    # The counterparts of both chosen members: the month of 2024 (2023 has no rows).
    ("prior_year", [(1, 1.0), (2, 2.0), (3, 4.0), (12, None)]),
])
async def test_several_values_of_an_ungrouped_period_are_the_chosen_periods(kind, expected):
    """Two years chosen by a filter with only months on rows: each row is
    that month of both years, and the comparison is calculated over the rows
    that follow from the two chosen members (Bug-11016, period from a filter).
    Known answers on PostgreSQL:
    ``integration/test_period_selection_known_answers_real_postgres.py``."""
    rows = await _sales_answer(
        kind,
        "SELECT month, amount_figure FROM sales WHERE year IN (2024, 2025) GROUP BY month",
        ["month"], [LogicalFilter("year", "in", [2024, 2025])],
    )
    assert sorted(rows) == expected


@pytest.mark.parametrize("order, expected", [
    ("SUM(amount) DESC", [(2025, 3, 70.0), (2025, 2, 30.0)]),
    ("SUM(amount) ASC", [(2025, 1, 10.0), (2025, 2, 30.0)]),
    ("SUM(amount_figure) DESC, month", [(2025, 3, 70.0), (2025, 2, 30.0)]),
])
async def test_period_figure_sorted_by_an_aggregate_expression(order, expected):
    """Bug-10849: top months by a total, with the period figure alongside.
    The sort and the limit apply after the asked year."""
    rows = await _sales_answer(
        "ytd",
        "SELECT year, month, amount_figure FROM sales WHERE year = 2025 "
        f"GROUP BY year, month ORDER BY {order} LIMIT 2",
        ["year", "month"], [LogicalFilter("year", "eq", 2025)],
    )
    assert rows == expected


@pytest.mark.parametrize("kind", ["ytd", "prior_year"])
def test_single_cohort_of_another_calendar_is_not_the_figure_period(kind):
    """Bug-10848: sales year to date grouped only by customer birth year has
    no period of the sale calendar to be calculated for."""
    from src.ir.logical_query import SemanticBindingError
    from src.rewrite.variant_date import query_variant_axes

    birth_year = SimpleNamespace(
        name="birth_year", is_time_dim=True, time_grain="year",
        hierarchy_id=label_id("h-birth"), source_column_id="birth-year",
    )
    measure = SimpleNamespace(
        name="amount_figure", variant_kind=kind, hierarchy_id=label_id("h-sale"),
        resolved_date_col_id=label_id("sale-date"),
    )
    bound = _query([measure], [birth_year], [])
    assert query_variant_axes(bound)["amount_figure"].dimensions([birth_year]) == []
    with pytest.raises(SemanticBindingError, match="independent time cohort") as refusal:
        _lift_period_figure_filters(bound, {"birth_year": birth_year}, predicate_stages={})
    assert "Add a period of the figure's own date" in str(refusal.value)


def test_or_on_other_fields_stays_on_the_scan():
    country = SimpleNamespace(name="country", is_time_dim=False, time_grain=None)
    year = SimpleNamespace(name="year", is_time_dim=True, time_grain="year")
    measure = SimpleNamespace(name="amount_ytd", variant_kind="ytd")
    bound = _raw_where_query(
        [measure], [year],
        "SELECT year, amount_ytd FROM m WHERE country = 'GB' OR country = 'FR' GROUP BY year",
    )
    inner, outer = _lift_period_figure_filters(bound, {"year": year, "country": country})
    assert (inner, outer) == ([], [])


def test_ordinary_sum_keeps_an_or_period():
    year = SimpleNamespace(name="year", is_time_dim=True, time_grain="year")
    measure = SimpleNamespace(name="amount", variant_kind=None)
    bound = _raw_where_query(
        [measure], [year],
        "SELECT year, amount FROM m WHERE year = 2025 OR year = 2026 GROUP BY year",
    )
    assert _lift_period_figure_filters(bound, {"year": year}) == ([], [])


def test_unflagged_filter_on_the_figure_date_is_refused():
    """Bug-10735. The figure's own date column is its period even when the
    dimension carries no time flag; inside the scan it would hide January to
    August from a September year to date."""
    import pytest
    from src.ir.logical_query import SemanticBindingError

    date = SimpleNamespace(
        name="business_date", is_time_dim=False, time_grain=None, source_column_id=label_id("col-date"),
    )
    year = SimpleNamespace(name="year", is_time_dim=True, time_grain="year", hierarchy_id=label_id("h-period"))
    month = SimpleNamespace(name="month", is_time_dim=True, time_grain="month", hierarchy_id=label_id("h-period"))
    measure = SimpleNamespace(
        name="amount_ytd", variant_kind="ytd", resolved_date_col_id=label_id("col-date"),
        hierarchy_id=label_id("h-period"),
    )
    bound = _query(
        [measure], [year, month],
        [LogicalFilter("business_date", "between", ["2026-09-01", "2026-09-30"])],
    )
    with pytest.raises(SemanticBindingError, match="Group the answer by the period"):
        _lift_period_figure_filters(
            bound, {"business_date": date, "year": year, "month": month},
        )


def test_unrelated_date_stays_a_population_filter():
    signup = SimpleNamespace(
        name="signup_date", is_time_dim=False, time_grain=None, source_column_id=label_id("col-signup"),
    )
    year = SimpleNamespace(name="year", is_time_dim=True, time_grain="year", hierarchy_id=label_id("h-period"))
    measure = SimpleNamespace(
        name="amount_ytd", variant_kind="ytd", resolved_date_col_id=label_id("col-date"),
        hierarchy_id=label_id("h-period"),
    )
    filters = [LogicalFilter("signup_date", "gte", "2020-01-01")]
    bound = _query([measure], [year], filters)
    inner, outer = _lift_period_figure_filters(bound, {"signup_date": signup, "year": year})
    assert (inner, outer) == (filters, [])


@pytest.mark.parametrize("column_type, is_population", [("date", True), ("integer", False)])
def test_second_business_date_is_a_population_filter(column_type, is_population):
    """Bug-10850: a flagged date column other than the figure's proven date
    (ship date) only limits which rows count. A numeric period part with no
    declared relationship may be the figure's own period and stays refused."""
    from src.ir.logical_query import SemanticBindingError

    ship = SimpleNamespace(
        name="ship_date", is_time_dim=True, time_grain="day", source_column_id=label_id("col-ship"),
    )
    year = SimpleNamespace(name="year", is_time_dim=True, time_grain="year", hierarchy_id=label_id("h-period"))
    measure = SimpleNamespace(
        name="amount_ytd", variant_kind="ytd", resolved_date_col_id=label_id("col-date"),
        hierarchy_id=label_id("h-period"),
    )
    filters = [LogicalFilter("ship_date", "gte", "2020-01-01")]
    bound = _query([measure], [year], filters)
    bound.deployed_shape.columns_by_id = {
        str(label_id("col-ship")): {"data_type": column_type}, str(label_id("col-date")): {"data_type": "date"},
    }
    dimensions = {"ship_date": ship, "year": year}
    if is_population:
        assert _lift_period_figure_filters(bound, dimensions, predicate_stages={}) == (filters, [])
    else:
        with pytest.raises(SemanticBindingError, match="Put it on a time hierarchy"):
            _lift_period_figure_filters(bound, dimensions, predicate_stages={})


@pytest.mark.parametrize("declared_axis",[False,True])
def test_independent_birth_year_cohort_uses_declared_period_axis(declared_axis):
    """A cohort's time role does not make it the transaction figure's axis."""
    import pytest
    from src.ir.logical_query import SemanticBindingError

    month = SimpleNamespace(
        name="sale_month", is_time_dim=True, time_grain="month",
        hierarchy_id=label_id("h-sale"), source_column_id=label_id("sale-month"),
    )
    birth_year = SimpleNamespace(
        name="birth_year", is_time_dim=True, time_grain="year",
        hierarchy_id=label_id("h-birth"), source_column_id="birth-year",
    )
    measure = SimpleNamespace(
        name="amount_ytd", variant_kind="ytd", hierarchy_id=label_id("h-sale") if declared_axis else None,
        resolved_date_col_id=label_id("sale-date"),
    )
    cohort = LogicalFilter("birth_year", "eq", 2000)
    period = LogicalFilter("sale_month", "eq", 9)
    bound = _query([measure], [month, birth_year], [cohort, period])
    if declared_axis:
        inner,outer = _lift_period_figure_filters(bound,{"sale_month":month,"birth_year":birth_year},predicate_stages={})
        assert inner == [cohort]
        assert outer == [period]
        # Aggregate owners retain fallback until their own cohort semantics
        # are proved; the correct source route owns restored execution.
        with pytest.raises(SemanticBindingError,match="independent time cohort"):
            _lift_period_figure_filters(bound,{"sale_month":month,"birth_year":birth_year})
    else:
        with pytest.raises(SemanticBindingError,match="independent time cohort"):
            _lift_period_figure_filters(bound,{"sale_month":month,"birth_year":birth_year},predicate_stages={})


@pytest.mark.parametrize("declaration", ["independent", "same", "near_match", "missing", "not_time"])
def test_explicit_uda_cohort_uses_pinned_declared_hierarchy(declaration):
    from src.ir.logical_query import SemanticBindingError

    date = SimpleNamespace(name="business_date", is_time_dim=True, time_grain="day",
                           source_column_id=label_id("sale-date"), hierarchy_id=None)
    year = SimpleNamespace(name="posting_year", is_time_dim=True, time_grain="year",
                           user_defined_attribute_id=label_id("posting-year"), hierarchy_id=None)
    measure = SimpleNamespace(name="amount_ytd", variant_kind="ytd", hierarchy_id=label_id("h-sale"),
                              resolved_date_col_id=label_id("sale-date"))
    cohort, period = LogicalFilter("posting_year", "eq", 2025), LogicalFilter("business_date", "eq", "2026-09-01")
    bound = _query([measure], [date, year], [cohort, period])
    bound.deployed_shape = SimpleNamespace(hierarchy_rows=[] if declaration == "missing" else [{
        "id": label_id("h-sale") if declaration == "same" else label_id("h-posting"), "name": "Posting calendar",
        "dimension_kind": "standard" if declaration == "not_time" else "time",
        # The figure's own hierarchy is built on the figure's date; a posting
        # calendar is built on the posting date.
        "date_config": {
            "source_attribute_id": label_id("sale-date") if declaration == "same" else label_id("posting-date"),
            "source_attribute_source": "physical_column",
        },
        "levels": [{"id": label_id("posting-level"), "name": "Year", "ordinal": 0,
                    "key_attribute_source": "user_defined_attribute",
                    "key_attribute_id": label_id("posting-year-near") if declaration == "near_match" else label_id("posting-year")}],
    }])
    if declaration in {"independent", "same"}:
        inner, outer = _lift_period_figure_filters(bound, {d.name: d for d in [date, year]}, predicate_stages={})
        assert inner == ([cohort] if declaration == "independent" else [])
        assert outer == ([period] if declaration == "independent" else [cohort, period])
    else:
        with pytest.raises(SemanticBindingError, match="independent time cohort"):
            _lift_period_figure_filters(bound, {d.name: d for d in [date, year]}, predicate_stages={})


def test_joined_calendar_levels_remain_one_figure_axis():
    """Calendar levels share the measure's hierarchy despite different columns."""
    year = SimpleNamespace(
        name="sale_year", is_time_dim=True, time_grain="year",
        hierarchy_id=label_id("h-sale"), source_column_id=label_id("calendar-year"),
    )
    month = SimpleNamespace(
        name="sale_month", is_time_dim=True, time_grain="month",
        hierarchy_id=label_id("h-sale"), source_column_id=label_id("calendar-month"),
    )
    measure = SimpleNamespace(
        name="amount_ytd", variant_kind="ytd", hierarchy_id=label_id("h-sale"),
        resolved_date_col_id=label_id("sale-date"),
    )
    period = LogicalFilter("sale_month", "eq", 9)
    bound = _query([measure], [year, month], [period])
    inner, outer = _lift_period_figure_filters(
        bound, {"sale_year": year, "sale_month": month},
    )
    assert inner == []
    assert outer == [period]


def test_mandatory_unselected_cohort_remains_inner():
    """A persona restriction is population, not an answer-period axis."""
    month = SimpleNamespace(
        name="sale_month", is_time_dim=True, time_grain="month",
        hierarchy_id=label_id("h-sale"), source_column_id=label_id("calendar-month"),
    )
    birth_year = SimpleNamespace(
        name="birth_year", is_time_dim=True, time_grain="year",
        hierarchy_id=label_id("h-birth"), source_column_id="birth-year",
    )
    measure = SimpleNamespace(
        name="amount_ytd", variant_kind="ytd", hierarchy_id=label_id("h-sale"),
        resolved_date_col_id=label_id("sale-date"),
    )
    persona = LogicalFilter("birth_year", "eq", 2000, mandatory=True)
    period = LogicalFilter("sale_month", "eq", 9)
    bound = _query([measure], [month], [persona, period])
    inner, outer = _lift_period_figure_filters(
        bound, {"sale_month": month, "birth_year": birth_year},
    )
    assert inner == [persona]
    assert outer == [period]


def test_period_in_having_is_refused():
    """Bug-10743. HAVING runs before the figure's window, so a prior-year
    figure would read an empty earlier year."""
    import pytest
    from src.ir.logical_query import SemanticBindingError

    year = SimpleNamespace(name="year", is_time_dim=True, time_grain="year")
    measure = SimpleNamespace(name="amount_prior_year", variant_kind="prior_year")
    bound = _query([measure], [year], [])
    bound.logical_query.raw_query = (
        "SELECT year, amount_prior_year FROM m GROUP BY year HAVING year = 2026"
    )
    with pytest.raises(SemanticBindingError, match="Group the answer by the period"):
        _lift_period_figure_filters(bound, {"year": year})


def test_having_on_completed_period_measure_refuses_base_statistic_filter():
    year = SimpleNamespace(name="year", is_time_dim=True, time_grain="year")
    measure = SimpleNamespace(name="amount_prior_year", variant_kind="prior_year")
    bound = _query([measure], [year], [])
    bound.logical_query.raw_query = (
        "SELECT year, amount_prior_year FROM m GROUP BY year HAVING SUM(amount_prior_year) > 0"
    )
    import pytest
    from src.ir.logical_query import SemanticBindingError
    with pytest.raises(SemanticBindingError, match="completed period"):
        _lift_period_figure_filters(bound, {"year": year})


def test_having_on_base_measure_is_kept_with_period_figure():
    year = SimpleNamespace(name="year", is_time_dim=True, time_grain="year")
    measure = SimpleNamespace(name="amount_prior_year", variant_kind="prior_year")
    bound = _query([measure], [year], [])
    bound.logical_query.raw_query = (
        "SELECT year, amount_prior_year FROM m GROUP BY year HAVING SUM(amount) > 0"
    )
    assert _lift_period_figure_filters(bound, {"year": year}) == ([], [])


def test_period_figure_alias_and_structured_predicates_refuse_before_window():
    import pytest
    from src.ir.logical_query import BoundMeasurePredicate, SelectExpression, SemanticBindingError
    measure = SimpleNamespace(name="amount_ytd", variant_kind="ytd")
    year = SimpleNamespace(name="year", is_time_dim=True, time_grain="year")
    for mode in ("alias", "structured", "filter", "where"):
        bound = _query([measure], [year], [])
        bound.logical_query.select_expressions = [SelectExpression(
            raw_text="SUM(amount_ytd) AS total", alias="total", classification="analytical",
            agg_function="sum", inner_column="amount_ytd", inner_literal=None,
        )]
        if mode == "alias":
            bound.logical_query.having_raw = "HAVING total > 150"
        elif mode == "structured":
            bound.resolved_measure_filters = [BoundMeasurePredicate(
                measure_id=label_id("measure-ytd"), measure_name="amount_ytd",
                effective_aggregation="sum", operator="gt", value=150,
            )]
        elif mode == "filter":
            bound.resolved_filters = [LogicalFilter("amount_ytd", "gt", 150)]
        else:
            bound.logical_query.raw_query = "SELECT amount_ytd FROM m WHERE amount_ytd > 150"
        with pytest.raises(SemanticBindingError, match="completed period"):
            _lift_period_figure_filters(bound, {"year": year})


@pytest.mark.parametrize("kind", ["qtd", "mtd", "wtd", "ytd_prior_year", "yoy_growth", "yoy_growth_pct", "lag", "trailing_n", "moving_avg_n"])
def test_history_dependent_variant_lifts_only_presentation_period(kind):
    date = SimpleNamespace(name="business_date", is_time_dim=True, time_grain="day")
    country = SimpleNamespace(name="country", is_time_dim=False, time_grain=None)
    measure = SimpleNamespace(name="figure", variant_kind=kind)
    question = LogicalFilter("business_date", "eq", "2026-10-04")
    mandatory = LogicalFilter("business_date", "gte", "2026-10-01", mandatory=True)
    population = LogicalFilter("country", "eq", "GB")
    bound = _query([measure], [date, country], [question, mandatory, population])
    assert _lift_period_figure_filters(bound, {"business_date": date, "country": country}) == ([mandatory, population], [question])


@pytest.mark.parametrize("grain", [
    ["cohort_year", "year", "month"], ["year", "month", "cohort_year"],
])
@pytest.mark.parametrize("calendars, january", [
    ({label_id("h-sale"): ("standard", None), label_id("h-cohort"): ("fiscal", 7)}, 10.0),
    # Bug-11016: a hierarchy's declared calendar type does no arithmetic. The
    # year is the hierarchy's own year level, as the model's rows hold it.
    ({label_id("h-sale"): ("fiscal", 7), label_id("h-cohort"): ("standard", None)}, 10.0),
])
async def test_year_to_date_uses_the_calendar_of_its_own_hierarchy(grain, calendars, january):
    """Bug-10882, Bug-11016: a second time field of another hierarchy is on
    the pivot. The figure restarts on the year level of its own hierarchy
    (January: 10), whichever field is listed first."""
    rows = await _sales_answer(
        "ytd",
        f"SELECT {', '.join(grain)}, amount_figure FROM sales WHERE year = 2025 "
        f"GROUP BY {', '.join(grain)}",
        grain, [LogicalFilter("year", "eq", 2025)], calendars=calendars,
    )
    by_month = {row[grain.index("month")]: row[-1] for row in rows}
    assert by_month[1] == january


def test_a_physical_column_cohort_on_its_own_declared_hierarchy_is_a_grouping():
    """Bug-10883: a posting-year column declared as a level of a second time
    hierarchy is a cohort beside the figure's own date, not an undeclared
    relationship."""
    date = SimpleNamespace(name="business_date", is_time_dim=True, time_grain="day",
                           source_column_id=label_id("sale-date"), hierarchy_id=None)
    year = SimpleNamespace(name="posting_year", is_time_dim=True, time_grain="year",
                           source_column_id=label_id("posting-year"), user_defined_attribute_id=None,
                           hierarchy_id=None)
    measure = SimpleNamespace(name="amount_ytd", variant_kind="ytd", hierarchy_id=label_id("h-sale"),
                              resolved_date_col_id=label_id("sale-date"))
    cohort, period = LogicalFilter("posting_year", "eq", 2025), LogicalFilter("business_date", "eq", "2026-09-01")
    bound = _query([measure], [date, year], [cohort, period])
    bound.deployed_shape = SimpleNamespace(hierarchy_rows=[{
        "id": label_id("h-posting"), "name": "Posting calendar", "dimension_kind": "time",
        "levels": [{"id": label_id("posting-level"), "name": "Year", "ordinal": 0,
                    "key_attribute_source": "physical_column", "key_attribute_id": label_id("posting-year")}],
    }])
    inner, outer = _lift_period_figure_filters(
        bound, {d.name: d for d in [date, year]}, predicate_stages={},
    )
    assert inner == [cohort]
    assert outer == [period]


_YEAR_ONLY = ((label_id("col-3"), "year"),)
_SAME_DATE = [_time_hierarchy(label_id("h-sale"), label_id("col-2"), levels=_SALE_LEVELS),
              _time_hierarchy(label_id("h-quarter"), label_id("col-2"), levels=_YEAR_ONLY)]
# As in the demo model: the figure's hierarchy names its period date through a
# joined calendar table; the second hierarchy names the figure's own fact date.
_FACT_DATE = [_time_hierarchy(label_id("h-sale"), label_id("calendar-date-key"), levels=_SALE_LEVELS),
              _time_hierarchy(label_id("h-quarter"), label_id("col-2"), levels=_YEAR_ONLY)]


@pytest.mark.parametrize("hierarchy_rows", [_SAME_DATE, _FACT_DATE], ids=["same-date", "fact-date"])
@pytest.mark.parametrize("kind", ["ytd", "prior_year"])
async def test_a_second_hierarchy_on_the_same_date_is_the_figure_period(kind, hierarchy_rows):
    """Bug-10848: the year of a second hierarchy built on the figure's own date
    and calendar is that figure's period. Grouped by it, and filtered by it,
    the answer equals the one for the figure's own hierarchy."""
    own = await _sales_answer(
        kind, "SELECT year, amount_figure FROM sales GROUP BY year", ["year"], [],
        hierarchy_rows=hierarchy_rows,
    )
    other = await _sales_answer(
        kind, "SELECT quarter_year, amount_figure FROM sales GROUP BY quarter_year",
        ["quarter_year"], [], hierarchy_rows=hierarchy_rows,
    )
    assert sorted(other) == sorted(own) and len(own) >= 2

    own = await _sales_answer(
        kind, "SELECT year, month, amount_figure FROM sales WHERE year = 2025 GROUP BY year, month",
        ["year", "month"], [LogicalFilter("year", "eq", 2025)], hierarchy_rows=hierarchy_rows,
    )
    other = await _sales_answer(
        kind,
        "SELECT year, month, amount_figure FROM sales WHERE quarter_year = 2025 GROUP BY year, month",
        ["year", "month"], [LogicalFilter("quarter_year", "eq", 2025)], hierarchy_rows=hierarchy_rows,
    )
    assert sorted(other) == sorted(own) and len(own) == 3


@pytest.mark.parametrize("rows, reason", [
    ([_time_hierarchy(label_id("h-sale"), label_id("col-2"), levels=_SALE_LEVELS),
      _time_hierarchy(label_id("h-quarter"), label_id("col-9"), levels=_YEAR_ONLY)], "another date"),
])
async def test_a_hierarchy_on_another_date_or_calendar_is_still_a_cohort(rows, reason):
    """Bug-10848: a hierarchy built on another date is a cohort and cannot be
    the only period. (A hierarchy on the same date with another declared
    calendar type is a period hierarchy like any other: Bug-11016.)"""
    from src.ir.logical_query import SemanticBindingError

    with pytest.raises(SemanticBindingError, match="independent time cohort"):
        await _sales_answer(
            "ytd", "SELECT quarter_year, amount_figure FROM sales GROUP BY quarter_year",
            ["quarter_year"], [], hierarchy_rows=rows,
        )


def test_a_figures_period_hierarchies_are_decided_by_its_date():
    """Bug-10848, Bug-10950, Bug-11016: the hierarchies that supply a figure's
    periods are those built on its date (its base measure's default date
    dimension)."""
    from src.rewrite.variant_date import resolve_variant_axis

    rows = [
        _time_hierarchy(label_id("h-sale"), label_id("col-2")), _time_hierarchy(label_id("h-quarter"), label_id("col-2")),
        _time_hierarchy(label_id("h-fiscal-january"), label_id("col-2"), "fiscal", 1),
        _time_hierarchy(label_id("h-fiscal-july"), label_id("col-2"), "fiscal", 7),
        _time_hierarchy(label_id("h-calendar"), label_id("calendar-date-key")),
        _time_hierarchy(label_id("h-birth"), label_id("col-9")),
        {"id": label_id("h-geo"), "dimension_kind": "standard", "levels": []},
    ]
    joins = [{"left_column_id": label_id("col-2"), "right_column_id": label_id("calendar-date-key")}]

    def _axis(hierarchy, date=label_id("col-2"), with_joins=True):
        figure = SimpleNamespace(
            name="figure", variant_kind="ytd", variant_of_measure_id=None,
            hierarchy_id=hierarchy, date_dimension_column_id=date,
            date_dimension_uda_id=None,
        )
        return resolve_variant_axis(
            figure, figure, bound_query=SimpleNamespace(persona_date_surface=None),
            hierarchy_rows=rows, joins=joins if with_joins else [],
        )

    # Bug-11016: every hierarchy built on the date supplies periods, whatever
    # its declared calendar type and whichever hierarchy the figure names.
    on_date = {str(label_id(h)) for h in ("h-sale", "h-quarter", "h-fiscal-january", "h-fiscal-july", "h-calendar")}
    for declared in (label_id("h-sale"), label_id("h-calendar"), label_id("h-fiscal-july"), None, label_id("h-unknown"), label_id("h-birth")):
        assert _axis(declared).hierarchy_ids == on_date
        assert _axis(declared).refusal is None
    assert _axis(None, date=label_id("col-9")).hierarchy_ids == {str(label_id("h-birth"))}
    # Without the declared join the calendar is not the figure's date.
    assert _axis(label_id("h-sale"), with_joins=False).hierarchy_ids == on_date - {str(label_id("h-calendar"))}


def test_a_calendar_reached_through_an_alias_supplies_the_periods_of_its_alias_date():
    """Bug-11012. In the query router the alias rows come from the version the
    query runs against: a calendar hierarchy supplies a figure's periods when
    an alias of the calendar table is joined to the figure's date."""
    from src.rewrite.variant_date import resolve_variant_axes

    rows = [_time_hierarchy("h-calendar", "cal.date_key"), _time_hierarchy("h-own", "settle.date")]
    joins = [
        {"left_column_id": "settle.date", "right_column_id": "cal_settle.date_key"},
        {"left_column_id": "target.month", "right_column_id": "cal_target.date_key"},
    ]
    shape = SimpleNamespace(
        tables_by_id={
            "cal": {"id": "cal", "alias_of_table_id": None},
            "cal_settle": {"id": "cal_settle", "alias_of_table_id": "cal"},
            "cal_target": {"id": "cal_target", "alias_of_table_id": "cal"},
        },
        columns_by_id={
            "cal.date_key": {"id": "cal.date_key", "model_table_id": "cal", "column_name": "date_key"},
            "cal_settle.date_key": {"id": "cal_settle.date_key", "model_table_id": "cal_settle", "column_name": "date_key"},
            "cal_target.date_key": {"id": "cal_target.date_key", "model_table_id": "cal_target", "column_name": "date_key"},
        },
    )

    def _ids(date, deployed=shape):
        figure = SimpleNamespace(
            name="figure", variant_kind="prior_month", variant_of_measure_id=None,
            hierarchy_id=None, date_dimension_column_id=date, date_dimension_uda_id=None,
        )
        bound = SimpleNamespace(
            resolved_measures=[figure], persona_date_surface=None, deployed_shape=deployed,
        )
        axis = resolve_variant_axes(bound, {"figure": figure}, hierarchy_rows=rows, joins=joins)["figure"]
        assert axis.refusal is None
        return axis.hierarchy_ids

    assert _ids("settle.date") == {str(label_id("h-calendar")), str(label_id("h-own"))}
    assert _ids("target.month") == {str(label_id("h-calendar"))}
    assert _ids("settle.created_at") == set()
    # Without the version's alias rows only a join to the table itself counts.
    assert _ids("settle.date", deployed=None) == {str(label_id("h-own"))}
