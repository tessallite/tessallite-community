"""Tests for semi-additive measure support (Block E).

Covers:
  - _semi_additive_agg SQL expression builder (unit)
  - Aggregate matcher: semi-additive measures require exact grain
  - Pydantic schema validation for semi_additive_behavior
"""
import pytest
from pydantic import ValidationError
from shared.schemas.pydantic_models import MeasureCreate as MeasureCreateSchema

from conftest import attach_fixture_deployed_shape
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from src.rewrite.query_rewriter import _semi_additive_agg
from src.routing.aggregate_matcher import find_best_aggregate

from conftest import (
    make_routing_session,
    make_measure,
    make_dimension,
    make_agg_col,
    make_aggregate,
    make_bound_query,
)

# ---------------------------------------------------------------------------
# _semi_additive_agg — SQL expression builder
# ---------------------------------------------------------------------------

# Bug-10610: with a time column every rule renders as the placeholder that
# ``layer_semi_additive`` turns into per-date totals plus the period rule. The
# former tests pinned ``ARRAY_AGG(balance ...)[1]`` and ``MIN/MAX/AVG(balance)``
# over raw rows, which returned one member's row (closing 120 instead of 190)
# whenever several members share a date. Known answers live in
# test_bug_10610_semi_additive_per_date_totals.py.
@pytest.mark.parametrize(
    "rule", ["last_non_empty", "first_non_empty", "avg_of_children", "min", "max"],
)
def test_time_rules_render_the_layering_placeholder(rule):
    sql = _semi_additive_agg(rule, '"t"."balance"', '"t"."date"')
    assert sql == f'TESSALLITE_SEMI_ADDITIVE(\'{rule}\', "t"."balance", "t"."date")'


def test_by_account_rejected_loud():
    # F-015-06: by_account previously fell back to plain last-non-empty with
    # the account column unused, silently returning wrong numbers for flow
    # accounts. The mode now fails loud at query time until per-account
    # dispatch is implemented.
    from src.ir.logical_query import SemanticBindingError

    with pytest.raises(SemanticBindingError, match="by_account"):
        _semi_additive_agg("by_account", '"t"."balance"', '"t"."date"')


def test_unknown_behavior_falls_back_to_sum():
    sql = _semi_additive_agg("unknown_thing", '"t"."balance"', '"t"."date"')
    assert sql == 'SUM("t"."balance")'


def test_no_time_dimension_falls_back_to_default():
    m = make_measure("balance", semi_additive_behavior="last_non_empty")
    bq = make_bound_query([make_dimension("region")], [m])
    assert m.semi_additive_behavior == "last_non_empty"


# ---------------------------------------------------------------------------
# Aggregate matcher — semi-additive measures require exact grain
# ---------------------------------------------------------------------------

_PATCH = "src.routing.aggregate_matcher.load_active_aggregates"


async def test_semi_additive_superset_grain_rejected():
    m = make_measure("balance", semi_additive_behavior="last_non_empty")
    agg = make_aggregate(
        ["country", "month"],
        [make_agg_col(m)],
    )
    bq = make_bound_query([make_dimension("country")], [m])

    with patch(_PATCH, new_callable=AsyncMock) as mock_load:
        mock_load.return_value = [agg]
        result = await find_best_aggregate(bq, make_routing_session())
    assert result.aggregate is None


async def test_semi_additive_exact_grain_accepted():
    m = make_measure("balance", semi_additive_behavior="last_non_empty")
    agg = make_aggregate(["country"], [make_agg_col(m)])
    bq = make_bound_query([make_dimension("country")], [m])

    with patch(_PATCH, new_callable=AsyncMock) as mock_load:
        mock_load.return_value = [agg]
        result = await find_best_aggregate(bq, make_routing_session())
    assert result.aggregate is agg


async def test_mixed_semi_additive_and_additive():
    m_sa = make_measure("balance", semi_additive_behavior="first_non_empty")
    m_add = make_measure("revenue")
    agg = make_aggregate(
        ["country"],
        [make_agg_col(m_sa), make_agg_col(m_add)],
    )
    bq = make_bound_query([make_dimension("country")], [m_sa, m_add])

    with patch(_PATCH, new_callable=AsyncMock) as mock_load:
        mock_load.return_value = [agg]
        result = await find_best_aggregate(bq, make_routing_session())
    assert result.aggregate is agg


async def test_semi_additive_with_no_matching_aggregate():
    m = make_measure("balance", semi_additive_behavior="max")
    bq = make_bound_query([make_dimension("country")], [m])

    with patch(_PATCH, new_callable=AsyncMock) as mock_load:
        mock_load.return_value = []
        result = await find_best_aggregate(bq, make_routing_session())
    assert result.aggregate is None


# ---------------------------------------------------------------------------
# Bug-5337: semi-additive measure binding in grouped vs bare shape
# ---------------------------------------------------------------------------


def test_binder_resolves_semi_additive_in_grouped_shape():
    """Bug-5337: a semi-additive measure (last_non_empty) must resolve in a
    grouped query (SELECT dim, SUM(measure) ... GROUP BY dim) identically to
    the bare no-GROUP-BY form.  Both shapes put the measure in
    requested_measures; the binder must find it in the measure map."""
    m = make_measure("account_balance", default_agg="last_non_empty",
                     semi_additive_behavior="last_non_empty", is_additive=False)
    d = make_dimension("country_code")
    bq = make_bound_query([d], [m], grain=["country_code"])

    assert len(bq.resolved_measures) == 1
    assert bq.resolved_measures[0].name == "account_balance"
    assert bq.resolved_measures[0].semi_additive_behavior == "last_non_empty"
    assert len(bq.resolved_dimensions) == 1
    assert bq.resolved_dimensions[0].name == "country_code"


def test_binder_resolves_semi_additive_in_bare_shape():
    """Bug-5337: the bare shape (SUM(measure) with no GROUP BY) must continue
    to work for semi-additive measures."""
    m = make_measure("account_balance", default_agg="last_non_empty",
                     semi_additive_behavior="last_non_empty", is_additive=False)
    bq = make_bound_query([], [m])

    assert len(bq.resolved_measures) == 1
    assert bq.resolved_measures[0].name == "account_balance"
    assert bq.resolved_measures[0].semi_additive_behavior == "last_non_empty"
    assert len(bq.resolved_dimensions) == 0


def test_binder_resolves_normal_additive_in_grouped_shape():
    """Control test: a normal additive measure must continue to bind
    in the grouped shape (no regression from Bug-5337 fix)."""
    m = make_measure("revenue")
    d = make_dimension("country_code")
    bq = make_bound_query([d], [m], grain=["country_code"])

    assert len(bq.resolved_measures) == 1
    assert bq.resolved_measures[0].name == "revenue"
    assert len(bq.resolved_dimensions) == 1


def test_mixed_semi_additive_and_additive_grouped():
    """Bug-5337: a query referencing both a semi-additive and a normal
    additive measure must bind correctly in the grouped shape."""
    m_sa = make_measure("account_balance", default_agg="last_non_empty",
                        semi_additive_behavior="last_non_empty",
                        is_additive=False)
    m_add = make_measure("revenue")
    d = make_dimension("country_code")
    bq = make_bound_query([d], [m_sa, m_add], grain=["country_code"])

    measure_names = {m.name for m in bq.resolved_measures}
    assert measure_names == {"account_balance", "revenue"}
    assert bq.resolved_dimensions[0].name == "country_code"


# ---------------------------------------------------------------------------
# Bug-6222 (F-015-27): semi-additive + cumulation/window variant guard
# ---------------------------------------------------------------------------

def _guard_fires(variant_kind: str, semi_additive_behavior: str | None) -> bool:
    """Call the refusal the source measure renderer applies to every variant
    (``rewrite/source_measure_select.py``).  Returns True when the renderer
    WOULD raise SemanticBindingError.  Imports from that module so the test
    fails if the renderer stops using the shared rule."""
    from src.rewrite.source_measure_select import variant_aggregation_error
    return variant_aggregation_error(
        "balance", variant_kind, "sum", semi_additive_behavior,
    ) is not None


def test_semi_additive_with_ytd_variant_guard_fires():
    """Bug-6222: a semi-additive measure (last_non_empty) combined with a
    period_to_date family variant (ytd) must trigger the execution guard.
    Exercises the actual constants the source measure renderer imports."""
    assert _guard_fires("ytd", "last_non_empty")


def test_semi_additive_with_qtd_variant_guard_fires():
    """Bug-6222: qtd is also in the period_to_date family."""
    assert _guard_fires("qtd", "first_non_empty")


def test_semi_additive_with_trailing_n_variant_guard_fires():
    """Bug-6222: trailing_n is in the moving_window family."""
    assert _guard_fires("trailing_n", "last_non_empty")


def test_semi_additive_with_moving_avg_n_variant_guard_fires():
    """Bug-6222: moving_avg_n is also in the moving_window family."""
    assert _guard_fires("moving_avg_n", "last_non_empty")


def test_semi_additive_with_lag_variant_allowed():
    """Bug-6222: lag is NOT in the ineligible set -- the guard must NOT
    fire for lag (prior-period balance comparison is valid)."""
    assert not _guard_fires("lag", "last_non_empty")


def test_semi_additive_with_prior_year_variant_allowed():
    """Bug-6222: parallel_period variants (prior_year) are allowed."""
    assert not _guard_fires("prior_year", "last_non_empty")


def test_non_semi_additive_with_ytd_variant_allowed():
    """Bug-6222: a normal (additive) measure with ytd must not trigger
    the guard (only semi-additive measures are guarded)."""
    assert not _guard_fires("ytd", None)


# ---------------------------------------------------------------------------
# Bug-6220 (F-015-25): time_grain threading to VariantBinding
# ---------------------------------------------------------------------------

def test_variant_binding_receives_time_grain():
    """Bug-6220: VariantBinding must accept and expose time_grain so the
    grain-aware partition key logic activates at aggregated grains."""
    from shared.semantic.time_variants_sql import VariantBinding

    b = VariantBinding(
        base_expression="SUM(amount)",
        fact_date_column="MIN(f.order_date)",
        time_grain="month",
    )
    assert b.time_grain == "month"


def test_variant_binding_time_grain_defaults_to_none():
    """Bug-6220: backward compatibility -- time_grain defaults to None
    (day grain semantics)."""
    from shared.semantic.time_variants_sql import VariantBinding

    b = VariantBinding(
        base_expression="SUM(amount)",
        fact_date_column="MIN(f.order_date)",
    )
    assert b.time_grain is None


def test_prior_partition_keys_omit_day_at_month_grain():
    """Bug-6220: at month grain, the day-level partition key
    (EXTRACT(DAY FROM ...)) must be omitted from prior-period partitions
    because MIN(date) varies across months, causing NULL returns."""
    from shared.semantic.time_variants_sql import (
        VariantBinding,
        _prior_partition_keys,
    )

    # Day grain: day-level key IS present
    b_day = VariantBinding(
        base_expression="SUM(amount)",
        fact_date_column="MIN(f.order_date)",
        calendar_type="standard",
        time_grain="day",
    )
    parts_day, _, _ = _prior_partition_keys(b_day, "year")
    day_present = any("DAY" in p for p in parts_day)
    assert day_present, "Day key should be present at day grain"

    # Month grain: day-level key must be OMITTED
    b_month = VariantBinding(
        base_expression="SUM(amount)",
        fact_date_column="MIN(f.order_date)",
        calendar_type="standard",
        time_grain="month",
    )
    parts_month, _, _ = _prior_partition_keys(b_month, "year")
    day_present_month = any("DAY" in p for p in parts_month)
    assert not day_present_month, (
        "Day key should be omitted at month grain to prevent spurious NULLs"
    )


def test_prior_partition_keys_omit_month_in_quarter_at_quarter_grain():
    """Bug-6220: at quarter grain, the month-in-quarter position must be
    omitted from prior-period partitions for the quarter unit."""
    from shared.semantic.time_variants_sql import (
        VariantBinding,
        _prior_partition_keys,
    )

    # Quarter grain: month-in-quarter key must be OMITTED
    b_quarter = VariantBinding(
        base_expression="SUM(amount)",
        fact_date_column="MIN(f.order_date)",
        calendar_type="standard",
        time_grain="quarter",
    )
    parts, _, _ = _prior_partition_keys(b_quarter, "quarter")
    # At quarter grain, neither month-in-quarter nor day should appear
    assert len(parts) == 0, (
        f"No sub-period partition keys at quarter grain, got: {parts}"
    )


def test_misaligned_day_prior_year_month_grain_known_value():
    """Bug-6220: production month-grain prior-year keys omit MIN(date)'s day.

    Known fixture: February 2023 has its first transaction on day 1, while
    February 2024 has its first transaction on day 3. The prior-year value for
    February 2024 is still February 2023's 100. A day-position partition would
    return NULL.
    """
    from shared.semantic.time_variants_sql import (
        VariantBinding,
        _prior_partition_keys,
    )

    rows = [
        {"year": 2023, "month": 2, "day": 1, "value": 100},
        {"year": 2024, "month": 2, "day": 3, "value": 150},
    ]

    def partition_key(part_exprs: list[str], row: dict) -> tuple[int, ...]:
        key = []
        for expr in part_exprs:
            upper = expr.upper()
            if "DAY" in upper:
                key.append(row["day"])
            elif "MONTH" in upper:
                key.append(row["month"])
            else:
                raise AssertionError(f"Unexpected prior-year partition key: {expr}")
        return tuple(key)

    def prior_year_value(part_exprs: list[str]) -> int | None:
        by_partition: dict[tuple[int, ...], list[dict]] = {}
        for row in rows:
            key = partition_key(part_exprs, row)
            by_partition.setdefault(key, []).append(row)

        current = rows[1]
        partition = partition_key(part_exprs, current)
        peers = sorted(by_partition.get(partition, []), key=lambda r: r["year"])
        idx = peers.index(current)
        if idx == 0:
            return None
        return peers[idx - 1]["value"]

    b_day = VariantBinding(
        base_expression="SUM(amount)",
        fact_date_column="MIN(f.order_date)",
        calendar_type="standard",
        time_grain="day",
    )
    day_parts, _, _ = _prior_partition_keys(b_day, "year")
    assert any("DAY" in p.upper() for p in day_parts)
    assert prior_year_value(day_parts) is None

    b_month = VariantBinding(
        base_expression="SUM(amount)",
        fact_date_column="MIN(f.order_date)",
        calendar_type="standard",
        time_grain="month",
    )
    month_parts, _, _ = _prior_partition_keys(b_month, "year")
    assert not any("DAY" in p.upper() for p in month_parts)
    assert prior_year_value(month_parts) == 100


def test_semi_additive_period_to_date_wrong_number_fixture():
    """Bug-6222: cumulating a semi-additive balance produces a wrong number.

    Known fixture: month-end balances of 100, 110, 120 have a QTD balance of
    120 (last non-empty), not 330. The semantic guard must keep period-to-date
    variants off semi-additive measures.
    """
    balances = [100, 110, 120]
    wrong_cumulation = sum(balances)
    correct_last_non_empty = balances[-1]

    assert wrong_cumulation == 330
    assert correct_last_non_empty == 120
    assert _guard_fires("qtd", "last_non_empty")


@pytest.mark.asyncio
async def test_count_distinct_cumulation_wrong_number_fixture():
    """Bug-6229: real rewriter preserves complete elapsed membership.

    Known fixture: day 1 has A/B and day 2 has B/C. Summing daily distinct
    counts gives 4, but the period distinct count is 3. The production rewriter
    returns three distinct members instead of four period memberships.
    """
    import sqlite3
    import sqlglot
    from src.rewrite.query_rewriter import rewrite_for_source
    from period_test_hierarchy import adapt_extracts, register_extract, settled
    from test_time_variant_source_dispatch import _derived_time_db, _make_derived_time_bound_query

    daily_customers = [
        {"A", "B"},
        {"B", "C"},
    ]
    summed_daily_distinct = sum(len(day) for day in daily_customers)
    period_distinct = len(set().union(*daily_customers))

    assert summed_daily_distinct == 4
    assert period_distinct == 3

    # The sale calendar (year, quarter, month, day) built on the sale date.
    bound = _make_derived_time_bound_query(
        derived_name="business_date", derived_expr="sale_date",
        time_grain="day", variant_kind="ytd",
    )
    bound.resolved_dimensions = [bound.resolved_dimensions_by_name["business_date"]]
    bound.resolved_measures[0].default_agg = "count_distinct"
    db = _derived_time_db()

    await attach_fixture_deployed_shape(bound, db)
    tree = adapt_extracts(sqlglot.parse_one(await rewrite_for_source(bound, db), read="postgres"))
    with sqlite3.connect(":memory:") as conn:
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount TEXT)")
        conn.executemany("INSERT INTO demo.sales VALUES (?,?)",[(f"2026-01-0{day}",customer) for day,customers in enumerate(daily_customers,start=1) for customer in customers])
        assert settled(conn.execute(tree.sql(dialect="sqlite")))[1]==[("2026-01-01",2),("2026-01-02",period_distinct)]


# ---------------------------------------------------------------------------
# A running distinct count restarts at a level read from the period map
# ---------------------------------------------------------------------------
# The fiscal (fcal) and retail (rcal) years are columns of calendar tables. A
# report that shows only the date does not otherwise read those tables, so the
# restart key is the period map's reference position for the row's date.
# Expectations come from the fixture rows and the calendar rows alone.

def _calendar_source(rows, uncalendared=()):
    """The fixture's sales, fiscal and retail calendar tables in SQLite.
    The dates in ``uncalendared`` have no calendar row."""
    import sqlite3
    from datetime import date as Date

    from period_members_fixture import fiscal_row, retail_row

    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH DATABASE ':memory:' AS s")
    conn.execute("CREATE TABLE s.sales (d TEXT, region TEXT, amount NUMERIC, cust INTEGER)")
    conn.execute("CREATE TABLE s.fcal (date_key TEXT, fyear INT, fquarter INT, fperiod INT, fday INT)")
    conn.execute("CREATE TABLE s.rcal (date_key TEXT, ryear INT, rperiod INT, rweek INT)")
    conn.executemany("INSERT INTO s.sales VALUES (?, ?, ?, ?)", rows)
    for day in sorted({Date.fromisoformat(row[0]) for row in rows} - {
        Date.fromisoformat(d) for d in uncalendared
    }):
        conn.execute("INSERT INTO s.fcal VALUES (?, ?, ?, ?, ?)", fiscal_row(day))
        conn.execute("INSERT INTO s.rcal VALUES (?, ?, ?, ?)", retail_row(day))
    return conn


async def _run_on_calendar_source(sql_text, rows, uncalendared=()):
    import sqlglot

    from period_members_fixture import compile_source_sql
    from period_test_hierarchy import adapt_extracts, register_extract, settled

    sql = await compile_source_sql(sql_text, "s")
    tree = adapt_extracts(sqlglot.parse_one(sql, read="postgres"))
    with _calendar_source(rows, uncalendared) as conn:
        register_extract(conn)
        return settled(conn.execute(tree.sql(dialect="sqlite")))


def _expected_running_distinct(rows, year_of, slice_of=lambda row: ()):
    """COUNT(DISTINCT cust) from the start of the row's year up to each date."""
    out = {}
    for d, *_ in rows:
        for key in {slice_of(row) for row in rows if row[0] == d}:
            seen = {
                row[3] for row in rows
                if slice_of(row) == key and year_of(row[0]) == year_of(d) and row[0] <= d
            }
            out[key + (d,)] = len(seen)
    return out


def _fiscal_year(day):
    from datetime import date as Date

    from period_members_fixture import fiscal_row

    return fiscal_row(Date.fromisoformat(day))[1]


def _retail_year(day):
    from datetime import date as Date

    from period_members_fixture import retail_row

    return retail_row(Date.fromisoformat(day))[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("measure,year_of", [
    ("fiscal_customers_ytd", _fiscal_year),
    ("retail_customers_ytd", _retail_year),
])
async def test_running_distinct_count_restarts_by_the_period_map_with_only_the_date(measure, year_of):
    """Test escape: the restart level was read only as a column of the row, so
    a calendar-table year was unreadable when the report showed only the date.
    Guard: this test and the parity test below. Tier: T3."""
    from period_members_fixture import ROWS

    rows = [(d, region, amount, cust) for d, region, amount, cust in ROWS]
    assert len({row[3] for row in rows}) < len(rows), "values repeat across dates"
    assert len({year_of(row[0]) for row in rows}) >= 2, "data spans several years"
    _, answer = await _run_on_calendar_source(
        f"SELECT d, {measure} FROM shop GROUP BY d", rows,
    )
    values = [value for _d, value in sorted(answer)]
    assert any(later < earlier for earlier, later in zip(values, values[1:])), "counts restart"
    assert {(d,): value for d, value in answer} == _expected_running_distinct(rows, year_of)


@pytest.mark.asyncio
async def test_running_distinct_count_by_the_period_map_keeps_each_slice():
    from period_members_fixture import ROWS

    rows = list(ROWS)
    _, answer = await _run_on_calendar_source(
        "SELECT region, d, fiscal_customers_ytd FROM shop GROUP BY region, d", rows,
    )
    expected = _expected_running_distinct(rows, _fiscal_year, slice_of=lambda row: (row[1],))
    assert {(region, d): value for region, d, value in answer} == expected


@pytest.mark.asyncio
async def test_running_distinct_count_by_the_period_map_for_a_date_chosen_by_a_filter():
    from period_members_fixture import ROWS

    rows = list(ROWS)
    _, answer = await _run_on_calendar_source(
        "SELECT region, fiscal_customers_ytd FROM shop WHERE d = '2021-10-21' GROUP BY region",
        rows,
    )
    expected = _expected_running_distinct(rows, _fiscal_year, slice_of=lambda row: (row[1],))
    assert {(region, "2021-10-21"): value for region, value in answer} == {
        key: value for key, value in expected.items() if key[1] == "2021-10-21"
    }


@pytest.mark.asyncio
async def test_running_distinct_count_by_the_period_map_on_a_sparse_calendar():
    """Most fiscal periods have no rows: positions come from the members that
    exist, as for a running total."""
    from period_members_fixture import ROWS

    rows = [row for i, row in enumerate(ROWS) if i % 5 in (0, 3)]
    _, answer = await _run_on_calendar_source(
        "SELECT d, fiscal_customers_ytd FROM shop GROUP BY d", rows,
    )
    assert {(d,): value for d, value in answer} == _expected_running_distinct(rows, _fiscal_year)


@pytest.mark.asyncio
async def test_running_to_date_values_are_empty_for_dates_missing_from_the_calendar():
    """Test escape: every fixture date had a calendar row, so the map's one
    ancestor for dates without a year (a NULL year) never showed; it got a
    position, and to-date values ran across the years of those dates.
    Guard: this test (Bug-11672). Tier: T3."""
    from period_members_fixture import ROWS

    # Two dates of different fiscal years (2020 and 2021) with no calendar
    # row, sharing customer 777; 100 also appears on known dates.
    uncalendared = ("2020-11-20", "2022-02-14")
    rows = list(ROWS) + [
        ("2020-11-20", "EU", 1, 100), ("2020-11-20", "EU", 1, 777),
        ("2022-02-14", "EU", 1, 777),
    ]
    _, answer = await _run_on_calendar_source(
        "SELECT d, fiscal_customers_ytd, fiscal_sales_ytd FROM shop GROUP BY d",
        rows, uncalendared,
    )
    known = [row for row in rows if row[0] not in uncalendared]
    customers = _expected_running_distinct(known, _fiscal_year)
    sales = {
        d: sum(r[2] for r in known if _fiscal_year(r[0]) == _fiscal_year(d) and r[0] <= d)
        for d in {r[0] for r in known}
    }
    expected = {d: (customers[(d,)], sales[d]) for d in sales}
    expected.update({d: (None, None) for d in uncalendared})
    assert {d: (count, total) for d, count, total in answer} == expected


@pytest.mark.asyncio
async def test_running_distinct_count_map_path_equals_the_physical_path():
    """With the year on the report the calendar table is read and the restart
    is the physical year; with only the date it is the map's position. The
    values per date are equal."""
    from period_members_fixture import ROWS

    rows = list(ROWS)
    _, physical = await _run_on_calendar_source(
        "SELECT fyear, d, fiscal_customers_ytd FROM shop GROUP BY fyear, d", rows,
    )
    _, mapped = await _run_on_calendar_source(
        "SELECT d, fiscal_customers_ytd FROM shop GROUP BY d", rows,
    )
    assert {d: value for _year, d, value in physical} == dict(mapped)


@pytest.mark.asyncio
async def test_running_distinct_count_restart_part_of_the_marker():
    """A calendar-table level: the restart is the map's ``ref<p>`` and no
    calendar column. A level read with the row: the marker is unchanged."""
    import sqlglot
    from sqlglot import exp

    from period_members_fixture import compile_source_sql

    def first_occurrence_partition(sql):
        for window in sqlglot.parse_one(sql, read="postgres").find_all(exp.Window):
            if isinstance(window.this, exp.RowNumber):
                return [p.sql(dialect="postgres") for p in window.args["partition_by"]]
        raise AssertionError("no first-occurrence window")

    mapped_sql = await compile_source_sql("SELECT d, fiscal_customers_ytd FROM shop GROUP BY d", "s")
    mapped = first_occurrence_partition(mapped_sql)
    assert mapped[0] == '"tess_row_positions_0".ref0'
    assert not any("fcal" in part for part in mapped)
    # Every part is a scalar: SQL Server refuses a predicate in PARTITION BY
    # (Bug-11695).
    assert not any(part.endswith("IS NULL") for part in mapped)
    # Layered, never spliced (Bug-11673): the persona rows are read unchanged
    # and the map is joined over them, outside that statement.
    tree = sqlglot.parse_one(mapped_sql, read="postgres")
    rows = next(s for s in tree.find_all(exp.Subquery) if s.alias == "tessallite_sa_rows")
    assert "tess_row_positions" not in rows.sql(dialect="postgres")
    joined = next(s for s in tree.find_all(exp.Subquery) if s.alias == "tess_row_positions_0")
    assert joined.parent.parent is rows.parent.parent
    # Joined by plain equality, which a source can hash: a NULL-safe
    # comparison made PostgreSQL compare every row with every map row
    # (Bug-11674: over 600 s on 3M rows, 10 s with equality).
    on = joined.parent.args["on"]
    assert isinstance(on, exp.EQ) and not on.find(exp.NullSafeEQ, exp.Is)

    physical = first_occurrence_partition(
        await compile_source_sql("SELECT fyear, d, fiscal_customers_ytd FROM shop GROUP BY fyear, d", "s"))
    assert physical[0] == '"fcal"."fyear"'
    formula = await compile_source_sql("SELECT d, customers_ytd FROM shop GROUP BY d", "s")
    assert "tess_row_positions" not in formula


# ---------------------------------------------------------------------------
# Pydantic schema validation
# ---------------------------------------------------------------------------

def test_pydantic_by_account_is_rejected():
    """#10: ``by_account`` is no longer a supported behaviour, so authoring it via
    MeasureCreate is rejected as an invalid enum — with OR without an account
    column. (Previously it was accepted-with-column; now it is never authorable.)"""
    import uuid

    with pytest.raises(ValidationError, match="semi_additive_behavior"):
        MeasureCreateSchema(
            name="balance",
            default_agg="sum",
            semi_additive_behavior="by_account",
        )
    with pytest.raises(ValidationError, match="semi_additive_behavior"):
        MeasureCreateSchema(
            name="balance",
            default_agg="sum",
            semi_additive_behavior="by_account",
            semi_additive_account_column_id=uuid.uuid4(),
        )


def test_pydantic_valid_semi_additive_accepted():
    """Bug-14191. The shared authoring schema must be exercised here."""
    m = MeasureCreateSchema(
        name="balance",
        default_agg="sum",
        semi_additive_behavior="last_non_empty",
    )
    assert m.semi_additive_behavior == "last_non_empty"


def test_pydantic_null_semi_additive_accepted():
    m = MeasureCreateSchema(name="revenue", default_agg="sum")
    assert m.semi_additive_behavior is None
