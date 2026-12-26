"""KNOWN-VALUE guards for the KPI wrong-numbers lane (L7), on real Postgres.

Every assertion here is a hand-computed figure, not a shape check. The bugs in
scope all return a plausible number, so "the SQL contains DATE_TRUNC" is not
evidence: only running the emitted SQL against real rows and comparing the
result to an arithmetic the reader can check by eye proves the fix.

Covered:

  * **Bug-9233 / Bug-9385 (CRITICAL, wrong numbers)** — a ``period_to_date``
    (YTD) KPI must return the CURRENT-YEAR total, never the all-time SUM. All
    four boundary cases are seeded: the first day of the period, a mid-period
    day, the anchor day itself (the upper boundary), the day AFTER the anchor,
    and two prior-period rows that must be EXCLUDED. An all-time SUM passes any
    test that does not check exclusion, so exclusion is asserted explicitly.

  * **Bug-8570 (wrong numbers)** — a semi-additive KPI combined with time
    intelligence must reduce EACH period to its closing/average value BEFORE
    the time-intelligence arithmetic. Un-reduced, the trailing sum of three
    months of daily balances is the sum of every row (370); reduced, it is the
    sum of the three monthly CLOSING balances (140).

  * **Bug-8573 (wrong numbers)** — ``first``/``last`` must reduce per period.

The KPI's model slug becomes the FROM table, so the test creates a table with
that exact name in an isolated schema and executes the compiled SQL verbatim.
``CURRENT_DATE`` is pinned to a fixed anchor so the expected figures are exact;
an unpinned pass then proves the real ``CURRENT_DATE`` form behaves the same.

Skipped unless ``TESSALLITE_VERSIONING_DB_URL`` (or the importer-harness URL)
points at a reachable Postgres.

Run:
    cd tessallite/services/model-service
    TESSALLITE_VERSIONING_DB_URL=postgresql+asyncpg://user:pw@localhost:5432/db \
      pytest tests/integration/test_kpi_period_and_semi_additive_values_db.py -v
"""
from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import AsyncIterator
from unittest.mock import AsyncMock, patch

from decimal import Decimal

import pytest

from shared.tests.scoped_records import scoped_scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from shared.middleware.action_throttle import reset_action_quotas

from ..result_fakes import FakeResult

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ.get(
    "TESSALLITE_IMPORTER_REHYDRATION_DB_URL"
)

# The KPI's model slug — also the physical table name in the isolated schema,
# so the compiled SQL runs verbatim.
_SLUG = "modelx"
_TIME_COL = "as_of_date"

# Pinned evaluation day. Fixed so every expected figure below is exact.
_ANCHOR = date(2026, 5, 15)

@pytest.fixture(autouse=True)
def isolate_action_quotas():
    """Each in-process API case starts with a fresh request budget."""
    reset_action_quotas()
    yield
    reset_action_quotas()


# (as_of_date, base_amount, balance). ``base_amount`` drives the YTD figures;
# ``balance`` drives the semi-additive figures.
_ROWS: list[tuple[date, float, float]] = [
    # --- prior period: MUST be excluded by a YTD window ---
    (date(2025, 1, 2), 700.0, 0.0),    # same day-of-year as an included row
    (date(2025, 12, 31), 1000.0, 0.0),  # the day before the period starts
    # --- current period ---
    (date(2026, 1, 1), 10.0, 10.0),    # first day of the period (boundary)
    (date(2026, 1, 31), 0.0, 20.0),    # January closing balance
    (date(2026, 2, 28), 0.0, 30.0),    # February closing balance
    (date(2026, 3, 1), 0.0, 100.0),
    (date(2026, 3, 2), 0.0, 120.0),
    (date(2026, 3, 3), 0.0, 90.0),     # March closing balance
    # Mid period. Deliberately in APRIL, not March: the semi-additive cases
    # below reduce over the March window, and a fourth March row carrying a
    # zero balance would change the closing/average figures under test.
    (date(2026, 4, 10), 20.0, 0.0),
    (date(2026, 5, 15), 30.0, 0.0),    # the anchor day itself (boundary)
    # --- after the anchor: MUST be excluded ---
    (date(2026, 5, 16), 500.0, 0.0),
]

# Hand-computed. YTD window is [2026-01-01, 2026-05-16):
#   included  10 (Jan 1) + 20 (Apr 10) + 30 (May 15) = 60
#   excluded  700 (2025-01-02), 1000 (2025-12-31), 500 (2026-05-16)
_EXPECTED_YTD_BASE_AMOUNT = 60.0
# Every base_amount row, for contrast. An all-time SUM returns this.
_EXPECTED_ALL_TIME_BASE_AMOUNT = 2260.0

# Daily balances 100 / 120 / 90 in March 2026.
_EXPECTED_MARCH_CLOSING_BALANCE = 90.0
_EXPECTED_MARCH_SUM_OF_ROWS = 310.0  # the wrong number a missing reduction gives


def _pin_today(sql: str) -> str:
    """Substitute the pinned anchor for CURRENT_DATE.

    Only the evaluation DAY changes; every window boundary the compiler emitted
    is left exactly as written, which is the behaviour under test.
    """
    return sql.replace("CURRENT_DATE", f"DATE '{_ANCHOR.isoformat()}'")


@asynccontextmanager
async def _seeded_schema(rows=None, *, time_type="date") -> AsyncIterator[object]:
    """Seed an isolated schema with *rows* (default ``_ROWS``).

    ``rows`` is explicit rather than global so a test needing a different shape
    (a NULL period to carry forward across; a prior period whose row SUM differs
    from its closing balance) does not perturb the figures every other test in
    this module hand-computed from ``_ROWS``.

    ``balance`` is NULLABLE: a semi-additive period that aggregates to NULL is
    exactly what carry-forward exists to fill, so the schema must be able to
    express one.
    """
    rows = _ROWS if rows is None else rows
    schema = f"kpi_known_values_{uuid.uuid4().hex}"
    boot = create_async_engine(_DB_URL, future=True)
    async with boot.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        await conn.execute(text(f'SET search_path TO "{schema}"'))
        await conn.execute(
            text(
                f'CREATE TABLE "{_SLUG}" ('
                f'"{_TIME_COL}" {time_type}, '
                '"base_amount" numeric NOT NULL, '
                '"balance" numeric)'
            )
        )
        for d, amount, bal in rows:
            await conn.execute(
                text(
                    f'INSERT INTO "{_SLUG}" ("{_TIME_COL}", "base_amount", '
                    '"balance") VALUES (:d, :a, :b)'
                ),
                {"d": d, "a": amount, "b": bal},
            )
    await boot.dispose()

    # ``server_settings`` pins search_path at connection startup for EVERY
    # pooled connection, so a checkout that skipped a connect-event hook cannot
    # silently resolve the model table in the wrong schema.
    engine = create_async_engine(
        _DB_URL,
        future=True,
        connect_args={"server_settings": {"search_path": schema}},
    )

    try:
        yield engine
    finally:
        drop = create_async_engine(_DB_URL, future=True)
        async with drop.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await drop.dispose()
        await engine.dispose()


async def _scalar(engine, sql: str) -> float | None:
    async with engine.connect() as conn:
        row = (await conn.execute(text(sql))).first()
    if row is None or row[0] is None:
        return None
    return float(row[0])


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not _DB_URL,
        reason=(
            "Set TESSALLITE_VERSIONING_DB_URL (or "
            "TESSALLITE_IMPORTER_REHYDRATION_DB_URL) to a reachable Postgres"
        ),
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("grain", "anchor", "expected"),
    [
        ("year", _ANCHOR, _EXPECTED_YTD_BASE_AMOUNT),
        ("year", _ANCHOR - timedelta(days=1), 30),
        ("month", _ANCHOR, 30),
    ],
)
async def test_period_to_date_respects_grain_and_source_date(grain, anchor, expected):
    rows = [(day, amount, amount) for day, amount, _ in _ROWS]
    async with _seeded_schema(rows) as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=anchor,
            expression=f'period_to_date(measure("balance"), "{grain}")',
            at_grain=None, non_additive_agg=None, calc_agg_mode="automatic",
            target_type=None, target_expression=None,
        )
        all_time = await _scalar(engine, f'SELECT SUM("base_amount") FROM "{_SLUG}"')
    assert response.value == expected
    assert all_time == _EXPECTED_ALL_TIME_BASE_AMOUNT


@pytest.mark.asyncio
async def test_period_to_date_uses_the_database_date():
    for _ in range(2):
        async with _seeded_schema([]) as engine:
            async with engine.begin() as conn:
                today = (await conn.execute(text("SELECT CURRENT_DATE"))).scalar_one()
                rows = [
                    (date(today.year - 1, 1, 2), 700),
                    (date(today.year - 1, 12, 31), 1000),
                    (date(today.year, 1, 1), 10),
                    (today, 30),
                    (today + timedelta(days=1), 500),
                ]
                await conn.execute(
                    text(f'INSERT INTO "{_SLUG}" ("{_TIME_COL}", base_amount, balance) VALUES (:d, :v, :v)'),
                    [{"d": day, "v": value} for day, value in rows],
                )
            response, _ = await _evaluate_production_kpi(
                engine, anchor=None, expression='period_to_date(measure("balance"), "year")',
                at_grain=None, non_additive_agg=None, calc_agg_mode="automatic",
                target_type=None, target_expression=None,
            )
            same_day = await _scalar(engine, f"SELECT (CURRENT_DATE = DATE '{today}')::int") == 1
        # Midnight passed between seeding and evaluation: the seeded rows
        # describe the previous day, so evaluate once more on the new day.
        if same_day:
            break
    # January 1 is both the first day of the year and today.
    assert response.value == 40


@pytest.mark.asyncio
@pytest.mark.parametrize(("aggregation", "expected"), [("avg", 40), ("min", 0), ("max", 100)])
async def test_period_to_date_preserves_the_authored_aggregate(aggregation, expected):
    rows = [
        (date(2026, 1, 1), 0, 100),
        (date(2026, 1, 2), 0, 20),
        (date(2026, 1, 2), 0, 0),
        (date(2026, 1, 2), 0, None),
    ]
    async with _seeded_schema(rows) as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR,
            expression=f'period_to_date({aggregation}(measure("balance")), "year")',
            at_grain=None, non_additive_agg=None, calc_agg_mode="automatic",
            target_type=None, target_expression=None,
        )
    assert response.value == expected


@pytest.mark.asyncio
async def test_period_to_date_counts_distinct_values_across_the_whole_window():
    rows = [
        (date(2026, 3, 1), 0, 10),
        (date(2026, 4, 1), 0, 10),
        (_ANCHOR, 0, 20),
        (_ANCHOR + timedelta(days=1), 0, 30),
    ]
    async with _seeded_schema(rows) as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR, expression='period_to_date(count_distinct(measure("balance")), "year")',
            at_grain=None, non_additive_agg=None, calc_agg_mode="automatic",
            target_type=None, target_expression=None,
        )
    assert response.value == 2


class TestSemiAdditiveReducesPerPeriod:
    """Bug-8573: ``last`` must return the closing balance, not the sum."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reduction, expected", [("first", 100), ("last", 90)])
    async def test_first_and_last_reduce_the_whole_day(self, reduction, expected):
        from src.kpi_compiler import CompilerContext, compile_expression

        ctx = CompilerContext(
            model_slug=_SLUG,
            time_column=_TIME_COL,
            at_grain="day",
            non_additive_agg=reduction,
            where_clause=(
                f'"{_TIME_COL}" >= DATE \'2026-03-01\' '
                f'AND "{_TIME_COL}" < DATE \'2026-04-01\''
            ),
        )
        sql = compile_expression('measure("balance")', ctx).sql

        rows = [
            (datetime(2026, 2, 28, 10), 0, 500),
            (datetime(2026, 3, 1, 8), 0, 30),
            (datetime(2026, 3, 1, 15), 0, 70),
            (datetime(2026, 3, 2, 9), 0, 120),
            (datetime(2026, 3, 3, 8), 0, 40),
            (datetime(2026, 3, 3, 14), 0, 50),
            (datetime(2026, 4, 1, 8), 0, 600),
        ]
        async with _seeded_schema(rows, time_type="timestamp") as engine:
            value = await _scalar(engine, sql)

        assert value == expected

    @pytest.mark.asyncio
    async def test_avg_reduces_over_the_daily_buckets(self):
        from src.kpi_compiler import CompilerContext, compile_expression

        ctx = CompilerContext(
            model_slug=_SLUG,
            time_column=_TIME_COL,
            at_grain="day",
            non_additive_agg="avg",
            where_clause=(
                f'"{_TIME_COL}" >= DATE \'2026-03-01\' '
                f'AND "{_TIME_COL}" < DATE \'2026-04-01\''
            ),
        )
        sql = compile_expression('measure("balance")', ctx).sql

        async with _seeded_schema() as engine:
            value = await _scalar(engine, sql)

        # (100 + 120 + 90) / 3
        assert value == pytest.approx(310.0 / 3.0)


class TestTimeIntelligenceAppliesTheReductionPerPeriod:
    """Bug-8570: reduce each period BEFORE the time-intelligence arithmetic."""

    @pytest.mark.asyncio
    async def test_trailing_sum_of_monthly_closing_balances(self):
        """Three months of daily balances.

        January closes at 20, February at 30, March at 90 (100/120/90).
        The trailing 3-month sum of CLOSING balances is 20 + 30 + 90 = 140.
        Un-reduced it would be every row in those months:
        10 + 20 + 30 + 100 + 120 + 90 = 370 — the Bug-8570 wrong number.
        """
        from src.api import kpis as kpis_mod

        async with _seeded_schema() as engine:
            issued: list[str] = []

            async def _router(model_id, sql, bearer, **kw):
                issued.append(sql)
                async with engine.connect() as conn:
                    rows = (
                        await conn.execute(text(_pin_today(sql)))
                    ).mappings().all()
                return {"rows": [dict(r) for r in rows]}

            with patch.object(kpis_mod, "_execute_via_router", _router):
                value = await kpis_mod._evaluate_expression_via_sql(
                    'trailing_sum(measure("balance"), 3, "month")',
                    uuid.uuid4(), _SLUG, "tok",
                    {"balance": SimpleNamespace(name="balance", default_agg="sum")},
                    SimpleNamespace(calc_agg_mode="semi_additive"),
                    time_column=_TIME_COL,
                    time_window_end_sql="DATE '2026-04-01'",
                    at_grain="day",
                    non_additive_agg="last",
                )

        assert not kpis_mod._is_evaluation_failure(value), (
            "Bug-8570: the reduction is threaded through the decomposition now, "
            "so this combination must SERVE rather than fail closed"
        )
        assert value == 140.0
        assert value != 370.0
        assert issued, "the decomposed path must reach the router"

    @pytest.mark.asyncio
    async def test_the_same_kpi_without_the_reduction_is_the_row_sum(self):
        """Control: drop the reduction and the number becomes the row sum, which
        is what makes 140 vs 370 a real difference rather than a coincidence."""
        from src.api import kpis as kpis_mod

        async with _seeded_schema() as engine:

            async def _router(model_id, sql, bearer, **kw):
                async with engine.connect() as conn:
                    rows = (
                        await conn.execute(text(_pin_today(sql)))
                    ).mappings().all()
                return {"rows": [dict(r) for r in rows]}

            with patch.object(kpis_mod, "_execute_via_router", _router):
                value = await kpis_mod._evaluate_expression_via_sql(
                    'trailing_sum(measure("balance"), 3, "month")',
                    uuid.uuid4(), _SLUG, "tok",
                    {"balance": SimpleNamespace(name="balance", default_agg="sum")},
                    SimpleNamespace(calc_agg_mode="automatic"),
                    time_column=_TIME_COL,
                    time_window_end_sql="DATE '2026-04-01'",
                )

        assert value == 370.0


# ---------------------------------------------------------------------------
# Bug-9482 — carry-forward
# ---------------------------------------------------------------------------

# A month with NO value to carry into, between two months that have one.
# Daily balances: January closes at 20, February aggregates to NULL, March
# closes at 90 (100 / 120 / 90).
_CARRY_ROWS: list[tuple[date, float, float | None]] = [
    (date(2026, 1, 31), 0.0, 20.0),
    (date(2026, 2, 28), 0.0, None),   # the gap carry-forward must fill
    (date(2026, 3, 1), 0.0, 100.0),
    (date(2026, 3, 2), 0.0, 120.0),
    (date(2026, 3, 3), 0.0, 90.0),
]

# Hand-computed monthly buckets: Jan 20, Feb NULL, Mar 310.
#   filled:   (20 + 20 + 310) / 3 = 116.666...   <- February carries January's 20
#   unfilled: (20 + 310) / 2      = 165.0        <- February is simply skipped
_EXPECTED_MONTHLY_AVG_CARRIED = (20.0 + 20.0 + 310.0) / 3.0
_EXPECTED_MONTHLY_AVG_UNFILLED = (20.0 + 310.0) / 2.0

# Daily buckets: 20, NULL, 100, 120, 90.
#   filled:   (20 + 20 + 100 + 120 + 90) / 5 = 70.0
#   unfilled: (20 + 100 + 120 + 90) / 4      = 82.5
_EXPECTED_DAILY_AVG_CARRIED = 70.0
_EXPECTED_DAILY_AVG_UNFILLED = 82.5


class TestCarryForwardIsExecutableAndFillsTheGap:
    """Bug-9482 — the emission must RUN, and the fill must change the number.

    Every carry-forward KPI used to emit SQL PostgreSQL rejects on EVERY
    version: the fill was wrapped around the AGGREGATE, and the PostgreSQL
    pre-pass turned that into an aggregate inside ``FILTER`` and an aggregate
    ``ORDER BY`` on a window function. Reproduced on 15.19 and 16.15.

    The tests that were supposed to guard this asserted ``"COALESCE" in sql``
    and ``"ARRAY_AGG" in sql`` and never executed anything, so they passed
    against SQL that could not run. Nothing short of executing it is evidence,
    and every assertion below is a figure computed by hand from
    ``_CARRY_ROWS`` — with the un-filled control beside it, so the number is
    evidence about the FILL and not about the arithmetic.

    Test escape: existing coverage ENSHRINED the broken shape.
    Guard: this class + test_kpi_compiler's no-aggregate-inside-a-window
    invariant. Tier: T3 (wrong numbers, db-integration scope).
    """

    @pytest.mark.asyncio
    async def test_monthly_average_carries_the_empty_month_forward(self):
        from src.kpi_compiler import CompilerContext, compile_expression

        def _ctx(carry: bool) -> CompilerContext:
            return CompilerContext(
                model_slug=_SLUG, time_column=_TIME_COL,
                at_grain="month", non_additive_agg="avg", carry_forward=carry,
            )

        carried_sql = compile_expression('measure("balance")', _ctx(True)).sql
        plain_sql = compile_expression('measure("balance")', _ctx(False)).sql

        async with _seeded_schema(_CARRY_ROWS) as engine:
            carried = await _scalar(engine, carried_sql)
            plain = await _scalar(engine, plain_sql)

        assert carried == pytest.approx(_EXPECTED_MONTHLY_AVG_CARRIED)
        assert plain == pytest.approx(_EXPECTED_MONTHLY_AVG_UNFILLED)
        assert carried != plain, (
            "carry_forward changed nothing: the empty February was skipped "
            "rather than carrying January's closing balance forward"
        )

    @pytest.mark.asyncio
    async def test_daily_average_carries_the_empty_day_forward(self):
        """The ``at_grain=day`` shape, whose inner query has a different column
        set (no raw time column) and therefore a different fill scope."""
        from src.kpi_compiler import CompilerContext, compile_expression

        def _ctx(carry: bool) -> CompilerContext:
            return CompilerContext(
                model_slug=_SLUG, time_column=_TIME_COL,
                at_grain="day", non_additive_agg="avg", carry_forward=carry,
            )

        async with _seeded_schema(_CARRY_ROWS) as engine:
            carried = await _scalar(
                engine, compile_expression('measure("balance")', _ctx(True)).sql,
            )
            plain = await _scalar(
                engine, compile_expression('measure("balance")', _ctx(False)).sql,
            )

        assert carried == pytest.approx(_EXPECTED_DAILY_AVG_CARRIED)
        assert plain == pytest.approx(_EXPECTED_DAILY_AVG_UNFILLED)

    @pytest.mark.asyncio
    async def test_closing_balance_with_carry_forward_still_closes_at_90(self):
        """``last`` + carry-forward: the fill must not move the closing balance.

        The reduction already skips NULL rows, so filling them cannot change
        which value is last. A different answer here would mean the fill leaked
        into the reduction.
        """
        from src.kpi_compiler import CompilerContext, compile_expression

        ctx = CompilerContext(
            model_slug=_SLUG, time_column=_TIME_COL,
            at_grain="day", non_additive_agg="last", carry_forward=True,
        )
        async with _seeded_schema(_CARRY_ROWS) as engine:
            value = await _scalar(
                engine, compile_expression('measure("balance")', ctx).sql,
            )

        assert value == _EXPECTED_MARCH_CLOSING_BALANCE  # 90.0

    @pytest.mark.asyncio
    async def test_carry_forward_alone_serves_the_closing_balance(self):
        """``carry_forward`` with NEITHER semi-additive half set.

        A gap-fill needs a period series, and the plain single-aggregate path
        has one row. The compiler routes this through the same bucketed builder
        using its documented half-configuration defaults (bucket by the KPI's
        own time column, reduce with ``last``) — the treatment ``at_grain``
        alone and ``non_additive_agg`` alone already get. The alternative is the
        model-wide SUM of a balance column (330 here), which is the exact wrong
        number the semi-additive machinery exists to prevent.
        """
        from src.kpi_compiler import CompilerContext, compile_expression

        ctx = CompilerContext(
            model_slug=_SLUG, time_column=_TIME_COL, carry_forward=True,
        )
        async with _seeded_schema(_CARRY_ROWS) as engine:
            value = await _scalar(
                engine, compile_expression('measure("balance")', ctx).sql,
            )
            row_sum = await _scalar(
                engine, f'SELECT SUM("balance") FROM "{_SLUG}"',
            )

        assert value == _EXPECTED_MARCH_CLOSING_BALANCE  # 90.0
        assert row_sum == 330.0
        assert value != row_sum

    @pytest.mark.asyncio
    async def test_aggregate_of_aggregate_with_carry_forward_runs_and_fills(self):
        """The third interacting wrap. ``row_first`` is used because every other
        calc_agg_mode emits nested aggregates for aggregate-of-aggregate — a
        SEPARATE, pre-existing defect tracked as Bug-9480, reproduced here at
        base as well as at tip.
        """
        from src.kpi_compiler import CompilerContext, compile_expression

        def _ctx(carry: bool) -> CompilerContext:
            return CompilerContext(
                model_slug=_SLUG, calc_agg_mode="row_first",
                time_column=_TIME_COL, inner_agg="sum", inner_grain="month",
                outer_agg="avg", carry_forward=carry,
            )

        async with _seeded_schema(_CARRY_ROWS) as engine:
            carried = await _scalar(
                engine, compile_expression('measure("balance")', _ctx(True)).sql,
            )
            plain = await _scalar(
                engine, compile_expression('measure("balance")', _ctx(False)).sql,
            )

        assert carried == pytest.approx(_EXPECTED_MONTHLY_AVG_CARRIED)
        assert plain == pytest.approx(_EXPECTED_MONTHLY_AVG_UNFILLED)

    @pytest.mark.asyncio
    async def test_the_business_definition_filter_still_reaches_the_base_scope(self):
        """The fill adds two scopes between the outer reduction and the base
        table. ``_inject_where`` finds the FIRST ``GROUP BY``, so the business
        definition's WHERE must still land on the base table — not on a wrapper
        that does not have the column.
        """
        from src.kpi_compiler import CompilerContext, compile_expression

        ctx = CompilerContext(
            model_slug=_SLUG, time_column=_TIME_COL,
            at_grain="month", non_additive_agg="avg", carry_forward=True,
            where_clause=(
                f'"{_TIME_COL}" >= DATE \'2026-03-01\' '
                f'AND "{_TIME_COL}" < DATE \'2026-04-01\''
            ),
        )
        async with _seeded_schema(_CARRY_ROWS) as engine:
            value = await _scalar(
                engine, compile_expression('measure("balance")', ctx).sql,
            )

        # March only: one bucket, 100 + 120 + 90 = 310.
        assert value == pytest.approx(310.0)


# ---------------------------------------------------------------------------
# Bug-8569 — the target leg must reduce the same way the value leg does
# ---------------------------------------------------------------------------

# February's row SUM (1029) is deliberately far from its CLOSING balance (30),
# so an un-reduced target leg cannot coincidentally produce the right figure.
#
# The anchor is mid-month on purpose. A ``period_to_date`` value compares against
# the prior period TO THE SAME POINT, so the target window is
# [1 February, anchor - 1 month) — every row below sits inside its own window at
# this anchor, and none of the figures depend on a month-end boundary.
_TARGET_LEG_ANCHOR = date(2026, 3, 15)
_TARGET_LEG_ROWS: list[tuple[date, float, float | None]] = [
    (date(2026, 2, 10), 0.0, 500.0),
    (date(2026, 2, 11), 0.0, 499.0),
    (date(2026, 2, 12), 0.0, 30.0),    # February CLOSING balance
    (date(2026, 3, 1), 0.0, 100.0),
    (date(2026, 3, 2), 0.0, 120.0),
    (date(2026, 3, 3), 0.0, 90.0),     # March CLOSING balance
]
_EXPECTED_VALUE_MARCH_CLOSING = 90.0
_EXPECTED_TARGET_FEBRUARY_CLOSING = 30.0
# What an un-reduced target leg serves instead: 500 + 499 + 30.
_UNREDUCED_FEBRUARY_ROW_SUM = 1029.0


async def _evaluate_production_kpi(
    engine, *, anchor: date | None, guided_formula=None, guided_window=None,
    guided_filters=None, saved_scope_overrides=None, deployed_hierarchy=None, security_sink=None,
    competing_hierarchies=(), reference_instant=None,
    **kpi_overrides,
):
    """Drive the PRODUCTION single-KPI path with a real-Postgres router.

    Returns ``(response, issued_sql)``. *anchor* pins ``CURRENT_DATE`` so every
    expected figure is exact; only the evaluation DAY is substituted, and every
    window boundary the compiler emitted is left exactly as written.

    The default KPI is an ordinary closing-balance scorecard (value = this
    month's closing balance, target = last month's). *kpi_overrides* replaces
    any field on it, so a caller can drive a different authored configuration
    through the same production entry point rather than a hand-built context.
    """
    from src.api import kpis as kpis_mod
    from src import kpi_deploy_resolver
    from src.kpi_evaluator import MeasureValueProvider
    from src.kpi_time_context import bind_time_context

    model_id = uuid.uuid4()
    time_dimension_id = uuid.uuid4()
    time_dim = SimpleNamespace(
        id=time_dimension_id, model_id=model_id, is_time_dim=True,
        name=_TIME_COL, source_column_id=None,
    )
    measure = SimpleNamespace(id=uuid.uuid4(), model_id=model_id, name="balance", default_agg="sum")
    amount_dim = SimpleNamespace(id=uuid.uuid4(), name="base_amount", is_time_dim=False, source_column_id=None)

    class _Db:
        async def get(self, _model, pk):
            return {time_dimension_id: time_dim, measure.id: measure}.get(pk)

        async def execute(self, statement):
            entity = statement.column_descriptions[0].get("entity")
            if entity is kpis_mod.Measure:
                return FakeResult([measure])
            if entity is kpis_mod.Dimension:
                return FakeResult([time_dim, amount_dim])
            return FakeResult()

    db = _Db()
    db.scalar = scoped_scalar(db)

    kpi = SimpleNamespace(
        id=uuid.uuid4(),
        name="Closing balance",
        display_name=None,
        expression='period_to_date(measure("balance"), "month")',
        kpi_type="single_measure",
        calc_agg_mode="semi_additive",
        at_grain="day",
        non_additive_agg="last",
        carry_forward=False,
        inner_agg=None, inner_grain=None, outer_agg=None,
        target_type="expression",
        target_value=None,
        target_measure_id=None,
        target_expression='prior_period(measure("balance"), "month")',
        target_period=None,
        direction="higher_is_better",
        presentation_type=None, presentation_meta=None,
        trend_period="month", trend_threshold=0.01,
        trend_sparkline_periods=12,
        format_token=None, format_custom=None, unit_label=None,
        null_display_value="N/A",
        business_definition=None,
        time_dimension_id=time_dimension_id,
    )
    if guided_formula is not None or guided_window is not None or guided_filters is not None:
        data = {"business_definition": {
            "builder": "business_kpi", "version": 1,
            "formula": {
                "type": "single_measure",
                **(guided_formula or {}),
                "measure_id": str(measure.id),
            },
            "time_window": {"dimension_id": str(time_dimension_id), **(guided_window or {})},
            "filters": [
                {**f, "dimension_id": str(time_dim.id if f["mode"] == "relative" else amount_dim.id)}
                for f in guided_filters or []
            ],
        }}
        await kpis_mod._validate_and_compile_business_definition(db, model_id, data)
        kpi_overrides = {
            "at_grain": None, "non_additive_agg": None, "calc_agg_mode": "automatic",
            "target_expression": None, "target_type": None, **data, **kpi_overrides,
        }
        if saved_scope_overrides:
            scope = data["business_definition"]["_compiled"]
            scope.pop("half_open_time_window", None)
            scope.pop("time_window_end_inclusive", None)
            scope.update(saved_scope_overrides)
    for key, val in kpi_overrides.items():
        setattr(kpi, key, val)

    issued: list[str] = []

    async def _router(_model_id, sql, _bearer, **_kw):
        issued.append(sql)
        day = anchor
        pinned = sql
        if reference_instant is not None:
            instant = reference_instant
            if "__kpi_reference_day" not in sql:
                day += timedelta(days=1)
                instant += timedelta(days=1)
            absolute = f"TIMESTAMPTZ '{instant.isoformat(sep=' ')}'"
            local = f"TIMESTAMP '{instant.replace(tzinfo=None).isoformat(sep=' ')}'"
            pinned = pinned.replace("CURRENT_TIMESTAMP", absolute).replace("NOW()", absolute)
            pinned = pinned.replace("LOCALTIMESTAMP", local)
        async with engine.connect() as conn:
            if day is not None:
                pinned = pinned.replace("CURRENT_DATE", f"DATE '{day.isoformat()}'")
            rows = (await conn.execute(text(pinned))).mappings().all()
        return {"rows": [dict(r) for r in rows]}

    snapshot = None
    evaluation_args = {}
    if deployed_hierarchy is not None:
        column_id = uuid.uuid4()
        served_dim = SimpleNamespace(**{**vars(time_dim), "source_column_id": column_id})
        time_dim.name = "Undeployed rename"
        snapshot = {
            "dimensions": [{"id": str(served_dim.id), "name": served_dim.name}],
            "hierarchies": [{
                **deployed_hierarchy,
                "date_config": {"source_attribute_id": str(column_id), "source_attribute_source": "physical_column"},
            }],
        }
        snapshot["hierarchies"].extend(
            {**snapshot["hierarchies"][0], **hierarchy} for hierarchy in competing_hierarchies
        )
        evaluation_args = {
            "model": SimpleNamespace(id=model_id, deployed_version_id=uuid.uuid4()),
            "served_rows": kpi_deploy_resolver.ServedSemanticRows([measure], [served_dim]),
        }
    with (
        bind_time_context(),
        patch.object(kpis_mod, "_execute_via_router", _router),
        patch.object(kpi_deploy_resolver, "_load_deployed_snapshot", return_value=snapshot),
    ):
        response = await kpis_mod._evaluate_single_kpi(
            kpi, db, model_id, _SLUG, "tok",
            MeasureValueProvider(),
            measure_map={measure.name: measure},
            security_sink=security_sink,
            **evaluation_args,
        )
    return response, issued


@pytest.mark.parametrize(("setup", "reason"), [
    (
        {"business_definition": {"time_window": {"preset": "this_year"}}},
        "date dimension",
    ),
    (
        {"guided_window": {"preset": "this_year"}, "deployed_hierarchy": {"calendar_type": "iso_week"}},
        "iso_week period levels",
    ),
], ids=["missing-date-dimension", "unsupported-calendar"])
@pytest.mark.parametrize("denied", [False, True], ids=["allowed", "restricted"])
async def test_guided_window_refusal_respects_row_security(setup, reason, denied):
    from shared.security.execute_contract import ROW_SECURITY_DENY_ALL_RULE_ID

    security_sink = {ROW_SECURITY_DENY_ALL_RULE_ID} if denied else set()
    async with _seeded_schema() as engine:
        response, issued = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR, security_sink=security_sink, **setup,
        )
    assert not issued
    assert response.value is None
    assert bool(response.row_security_restricted) is denied
    assert response.evaluation_failed is not denied
    if denied:
        assert response.evaluation_failure_reason is None
    else:
        assert reason in response.evaluation_failure_reason


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_scope", [None, {"ti_type": "prior_period"}], ids=["new", "saved"])
@pytest.mark.parametrize("anchor, expected", [(date(2026, 5, 15), 30), (date(2026, 5, 30), 150)])
async def test_guided_lag_shifts_by_the_requested_number_of_periods(saved_scope, anchor, expected):
    rows = [
        (datetime(2026, 2, 15, 13), 0, 30),
        (datetime(2026, 2, 16), 0, 100),
        (datetime(2026, 2, 28, 23, 59, 59, 999999), 0, 20),
        (datetime(2026, 3, 1), 0, 900),
        (datetime(2026, 4, 15, 13), 0, 70),
    ]
    async with _seeded_schema(rows, time_type="timestamp") as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=anchor,
            guided_formula={"time_calculation": {"type": "lag", "periods": 3, "grain": "month"}},
            saved_scope_overrides=saved_scope,
        )
    assert response.value == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("expression", "anchor", "expected"), [
    ('lead(measure("balance"), 2, "month")', date(2026, 3, 15), 144),
    ('lead(measure("balance"), 2, "month")', date(2026, 2, 15), None),
    ('cagr(measure("balance"), 2)', date(2026, 5, 15), Decimal("0.2")),
    ('cagr(measure("balance"), 1)', date(2026, 5, 15), None),
])
async def test_formula_periods_use_the_requested_offset_without_bridging_gaps(expression, anchor, expected):
    rows = [(date(2024, 5, 2), 0, 100), (date(2026, 5, 2), 0, 144)]
    async with _seeded_schema(rows) as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=anchor, expression=expression,
            at_grain=None, non_additive_agg=None, calc_agg_mode="automatic",
            target_type=None, target_expression=None,
        )
    assert response.evaluation_failure_reason is None
    assert response.value == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("calculation, anchor", [
    ("lead", date(2026, 1, 30)),
    ("prior_period", date(2026, 3, 30)),
])
async def test_implicit_month_shift_includes_the_last_day_of_a_shorter_month(calculation, anchor):
    rows = [
        (datetime(2026, 2, 28, 23, 59, 59, 999999), 0, 20),
        (datetime(2026, 3, 1), 0, 900),
    ]
    async with _seeded_schema(rows, time_type="timestamp") as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=anchor,
            guided_formula={"time_calculation": {"type": calculation, "periods": 1, "grain": "month"}},
        )
    assert response.value == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [False, True], ids=["new", "saved"])
@pytest.mark.parametrize("window, old_predicates, expected", [
    ({"preset": "today"}, [f'"{_TIME_COL}" = CURRENT_DATE'], 30),
    ({"preset": "custom_range", "start": "2026-05-14", "end": "2026-05-15"}, [
        f"\"{_TIME_COL}\" >= '2026-05-14'",
        f"\"{_TIME_COL}\" <= '2026-05-15'",
    ], 50),
], ids=["today", "custom"])
async def test_guided_windows_include_the_entire_final_day(window, old_predicates, expected, saved):
    rows = [
        (datetime(2026, 5, 13, 23, 59), 0, 100),
        (datetime(2026, 5, 14, 12), 0, 20),
        (datetime(2026, 5, 15), 0, 10),
        (datetime(2026, 5, 15, 23, 59, 59, 999999), 0, 20),
        (datetime(2026, 5, 16), 0, 100),
    ]
    saved_scope = {
        "time_window_predicates": old_predicates,
        "where_clause": " AND ".join(old_predicates),
    } if saved else None
    async with _seeded_schema(rows, time_type="timestamp") as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR, guided_window=window, saved_scope_overrides=saved_scope,
        )
    assert response.value == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [False, True], ids=["new", "saved"])
@pytest.mark.parametrize("include_today, expected", [
    (True, (30, 60)), (False, (50, 100)), (None, (50, 100)),
], ids=["include-today", "completed-days", "unchecked-default"])
async def test_rolling_window_counts_exactly_the_requested_days(saved, include_today, expected):
    rows = [
        (datetime(2026, 5, 7, 23, 59), 200, 100),
        (datetime(2026, 5, 8), 80, 40),
        (datetime(2026, 5, 9), 20, 10),
        (datetime(2026, 5, 15, 23, 59, 59, 999999), 40, 20),
        (datetime(2026, 5, 16), 400, 200),
    ]
    window = {"preset": "last_7_days"}
    if include_today is not None:
        window["include_incomplete_period"] = include_today
    saved_scope = None
    if saved:
        start = "CURRENT_DATE - INTERVAL '7 days'"
        tomorrow = "CURRENT_DATE + INTERVAL '1 day'"
        end = f"LEAST({tomorrow}, CURRENT_DATE)" if include_today is False else tomorrow
        predicates = [f'"{_TIME_COL}" >= {start}', f'"{_TIME_COL}" < {end}']
        saved_scope = {
            "time_window_start_sql": start,
            "time_window_end_sql": end,
            "time_window_end_inclusive": False,
            "time_window_predicates": predicates,
            "where_clause": " AND ".join(predicates),
        }
    async with _seeded_schema(rows, time_type="timestamp") as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR, saved_scope_overrides=saved_scope,
            guided_window=window,
            target_type="expression", target_expression='measure("base_amount")',
        )
    assert (response.value, response.target) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("preset, saved_state, expected", [
    ("today", None, 30),
    ("today", "legacy", 30),
    ("last_30_days", None, 40),
    ("last_30_days", "legacy", 40),
    ("last_30_days", "half-open", 40),
], ids=["today-new", "today-saved", "rolling-new", "rolling-lower-bound", "rolling-half-open"])
async def test_guided_relative_filter_keeps_the_deployed_date_and_other_filters(preset, saved_state, expected):
    rows = [
        (datetime(2026, 4, 15, 23, 59), 1, 300),
        (datetime(2026, 4, 16), 1, 10),
        (datetime(2026, 5, 15, 0), 1, 10),
        (datetime(2026, 5, 15, 13), 1, 20),
        (datetime(2026, 5, 15, 14), 2, 100),
        (datetime(2026, 5, 16, 0), 1, 200),
    ]
    saved_scope = None
    if saved_state:
        old_start = "CURRENT_DATE - INTERVAL '30 days'"
        tomorrow = "CURRENT_DATE + INTERVAL '1 day'"
        predicates = (
            [f'"{_TIME_COL}" = CURRENT_DATE'] if preset == "today"
            else [f'"{_TIME_COL}" >= {old_start}']
        )
        if saved_state == "half-open":
            predicates.append(f'"{_TIME_COL}" < {tomorrow}')
        predicates.append('"base_amount" = 1')
        saved_scope = {"filter_predicates": predicates, "where_clause": " AND ".join(predicates)}
        if saved_state == "half-open":
            saved_scope["time_window_end_inclusive"] = False
    async with _seeded_schema(rows, time_type="timestamp") as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR, saved_scope_overrides=saved_scope, deployed_hierarchy={},
            guided_filters=[
                {"mode": "relative", "operator": "eq", "values": [preset]},
                {"mode": "fixed", "operator": "eq", "value": 1},
            ],
        )
    assert response.value == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("formula", "target_grain", "expected"), [
    ('period_to_date(measure("balance"), "year")', "year", (200, 120)),
    ('lag(measure("balance"), 1, "month")', "month", (80, 40)),
    ('lead(measure("balance"), 1, "month")', "month", (200, 120)),
    ('cagr(measure("balance"), 1)', "year", (200 / 120 - 1, 1)),
], ids=["year-to-date", "lag", "lead", "annual-growth"])
async def test_prior_period_goal_recomputes_the_value_formula(formula, target_grain, expected):
    amounts = [
        (date(2024, 6, 1), 20), (date(2024, 7, 1), 40),
        (date(2025, 6, 1), 50), (date(2025, 7, 1), 70),
        (date(2026, 5, 1), 40), (date(2026, 6, 1), 80), (date(2026, 7, 1), 120),
        (date(2026, 7, 16), 900), (date(2026, 8, 1), 200),
    ]
    async with _seeded_schema([(day, amount, amount) for day, amount in amounts]) as engine:
        response, issued = await _evaluate_production_kpi(
            engine, anchor=date(2026, 7, 15), expression=formula,
            calc_agg_mode="automatic", at_grain=None, non_additive_agg=None,
            target_type="prior_period", target_period=target_grain, target_expression=None,
            deployed_hierarchy={"calendar_type": "fiscal", "fiscal_year_start_month": 6},
        )
    assert not response.evaluation_failed
    assert (float(response.value), float(response.target)) == pytest.approx(expected)
    assert sum("__kpi_reference_day" in sql for sql in issued) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("comparison", "grain", "expected"), [
    ("mom", "month", 0.5),
    ("qoq", "quarter", 1.0),
])
async def test_guided_growth_and_its_saved_formula_return_the_same_rate(comparison, grain, expected):
    from src.kpi_business_builder import compile_business_definition

    measure_id = str(uuid.uuid4())
    definition = {
        "formula": {"type": "compare_periods", "comparison": comparison, "measure_id": measure_id},
    }
    formula = compile_business_definition(definition, {measure_id: "balance"}, {}).expression
    amounts = [
        (date(2026, 3, 1), 60), (date(2026, 5, 1), 80), (date(2026, 6, 1), 120),
        (date(2026, 6, 16), 900),
    ]
    async with _seeded_schema([(day, amount, amount) for day, amount in amounts]) as engine:
        kwargs = dict(
            anchor=date(2026, 6, 15), calc_agg_mode="automatic", at_grain=None,
            non_additive_agg=None, target_type=None, target_expression=None,
            deployed_hierarchy={"calendar_type": "fiscal", "fiscal_year_start_month": 6},
        )
        guided, _ = await _evaluate_production_kpi(engine, guided_formula=definition["formula"], **kwargs)
        standalone, _ = await _evaluate_production_kpi(engine, expression=formula, **kwargs)
        old_formula = f'prior_period(measure("balance"), "{grain}")'
        legacy, _ = await _evaluate_production_kpi(
            engine, guided_formula=definition["formula"], expression=old_formula,
            saved_scope_overrides={"expression": old_formula}, **kwargs,
        )
    assert float(guided.value) == pytest.approx(expected)
    assert float(standalone.value) == pytest.approx(expected)
    assert float(legacy.value) == pytest.approx(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["CURRENT_DATE", "now()", "LOCALTIMESTAMP"])
async def test_plain_value_and_target_use_the_first_source_day_and_time(end):
    amounts = [
        (datetime(2026, 7, 15, 12), 40, 20),
        (datetime(2026, 7, 16), 180, 90),
    ]
    async with _seeded_schema(amounts, time_type="timestamp") as engine:
        response, issued = await _evaluate_production_kpi(
            engine, anchor=date(2026, 7, 15),
            reference_instant=datetime(2026, 7, 15, 23, 59, tzinfo=timezone.utc),
            guided_window={"preset": "custom_range", "start": "CURRENT_DATE", "end": end},
            target_type="expression", target_expression='sum(measure("base_amount"))',
        )
    assert (response.value, response.target) == (20, 40)
    assert sum("__kpi_reference_day" in sql for sql in issued) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("calculation, grain, start, end, expected", [
    ("lag", "month", "2026-03-25", "2026-03-30", (40, 80)),
    ("lead", "month", "2026-01-25", "2026-01-30", (40, 80)),
    ("prior_period", "month", "2026-03-25", "CAST(CURRENT_DATE AS DATE)", (40, 80)),
    ("percentage_change", "month", "2026-03-25", "2026-03-30", (1, 1)),
    ("cagr", "year", "2024-02-25", "2024-02-28", (1, 1)),
    ("lag", "month", "2026-03-25", "2026-03-30T12:00:00", (25, 50)),
], ids=["lag", "lead", "prior-period-computed-end", "growth", "cagr", "timestamp-cutoff"])
async def test_shifted_custom_window_keeps_its_final_day(calculation, grain, start, end, expected):
    rows = [
        (datetime(2023, 2, 28, 23, 59, 59, 999999), 80, 40),
        (datetime(2023, 3, 1), 200, 100),
        (datetime(2024, 2, 28, 23, 59, 59, 999999), 160, 80),
        (datetime(2024, 2, 29), 200, 100),
        (datetime(2026, 1, 28, 23, 59, 59, 999999), 40, 20),
        (datetime(2026, 1, 29), 200, 100),
        (datetime(2026, 2, 24, 23, 59), 200, 100),
        (datetime(2026, 2, 25), 20, 10),
        (datetime(2026, 2, 28, 12), 30, 15),
        (datetime(2026, 2, 28, 23, 59, 59, 999999), 30, 15),
        (datetime(2026, 3, 1), 200, 100),
        (datetime(2026, 3, 30, 23, 59, 59, 999999), 160, 80),
        (datetime(2026, 3, 31), 200, 100),
    ]
    target = {
        "lag": 'lag(measure("base_amount"), 1, "month")',
        "lead": 'lead(measure("base_amount"), 1, "month")',
        "prior_period": 'prior_period(measure("base_amount"), "month")',
        "percentage_change": 'prior_period(pct_change(measure("base_amount"), "month"), "month")',
        "cagr": 'cagr(measure("base_amount"), 1)',
    }[calculation]
    async with _seeded_schema(rows, time_type="timestamp") as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=date(2026, 3, 30),
            guided_window={"preset": "custom_range", "start": start, "end": end},
            guided_formula={"time_calculation": {"type": calculation, "grain": grain, "periods": 1}},
            target_type="expression", target_expression=target,
        )
    assert (response.value, response.target) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("window, saved_bounds, expected", [
    ({"preset": "today"}, None, (40, 80)),
    ({"preset": "today"}, ("CURRENT_DATE", "CURRENT_DATE + INTERVAL '1 day'"), (40, 80)),
    ({"preset": "last_7_days", "include_incomplete_period": True}, None, (90, 180)),
    ({"preset": "last_7_days", "include_incomplete_period": True},
     ("CURRENT_DATE - INTERVAL '6 days'", "CURRENT_DATE + INTERVAL '1 day'"), (90, 180)),
    ({"preset": "last_7_days"}, None, (100, 200)),
    ({"preset": "last_7_days"}, ("CURRENT_DATE - INTERVAL '7 days'", "CURRENT_DATE"), (100, 200)),
    ({"preset": "this_month", "include_incomplete_period": False}, None, (300, 600)),
    ({"preset": "this_month", "include_incomplete_period": False},
     ("DATE_TRUNC('month', CURRENT_DATE)",
      "LEAST(DATE_TRUNC('month', CURRENT_DATE) + INTERVAL '1 month', CURRENT_DATE)"), (300, 600)),
    ({"preset": "this_week", "include_incomplete_period": False}, None, (None, None)),
    ({"preset": "last_complete_week"}, None, (60, 120)),
    ({"preset": "last_complete_month", "include_incomplete_period": False}, None, (50, 100)),
], ids=[
    "today", "today-saved", "rolling-include-today", "rolling-include-today-saved",
    "rolling-completed-days", "rolling-completed-days-saved", "capped-month", "capped-month-saved",
    "empty-week", "complete-week", "complete-month",
])
async def test_shifted_preset_windows_keep_their_calendar_boundaries(window, saved_bounds, expected):
    rows = [
        (datetime(2026, 1, 31, 23, 59, 59, 999999), 100, 50),
        (datetime(2026, 2, 1), 200, 100),
        (datetime(2026, 2, 22, 23, 59, 59, 999999), 200, 100),
        (datetime(2026, 2, 23), 20, 10),
        (datetime(2026, 2, 24), 40, 20),
        (datetime(2026, 2, 27), 60, 30),
        (datetime(2026, 2, 28, 23, 59, 59, 999999), 80, 40),
        (datetime(2026, 3, 1), 200, 100),
    ]
    saved_scope = None
    if saved_bounds:
        start, end = saved_bounds
        predicates = [f'"{_TIME_COL}" >= {start}', f'"{_TIME_COL}" < {end}']
        saved_scope = {
            "time_window_start_sql": start,
            "time_window_end_sql": end,
            "time_window_end_inclusive": False,
            "time_window_predicates": predicates,
            "where_clause": " AND ".join(predicates),
        }
    async with _seeded_schema(rows, time_type="timestamp") as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=date(2026, 3, 30),
            guided_window=window, saved_scope_overrides=saved_scope,
            guided_formula={"time_calculation": {"type": "lag", "grain": "month", "periods": 1}},
            target_type="expression", target_expression='prior_period(measure("base_amount"), "month")',
        )
    assert (response.value, response.target) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [False, True], ids=["new", "saved"])
@pytest.mark.parametrize("time_calc", [None, {"type": "trailing_sum", "grain": "month", "periods": 1}],
                         ids=["scalar", "time-intelligence"])
async def test_guided_timestamp_range_keeps_exact_inclusive_end(saved, time_calc):
    rows = [
        (datetime(2026, 5, 1, 8), 0, 100),
        (datetime(2026, 5, 1, 9), 0, 10),
        (datetime(2026, 5, 1, 12), 0, 20),
        (datetime(2026, 5, 1, 12, 0, 0, 1), 0, 200),
    ]
    old_predicates = [
        f"\"{_TIME_COL}\" >= '2026-05-01T09:00:00'",
        f"\"{_TIME_COL}\" < CAST('2026-05-01T12:00:00' AS DATE) + INTERVAL '1 day'",
    ]
    saved_scope = {
        "half_open_time_window": True,
        "time_window_predicates": old_predicates,
        "where_clause": " AND ".join(old_predicates),
        "time_window_end_sql": "CAST('2026-05-01T12:00:00' AS DATE) + INTERVAL '1 day'",
    } if saved else None
    async with _seeded_schema(rows, time_type="timestamp") as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR,
            guided_window={"preset": "custom_range", "start": "2026-05-01T09:00:00", "end": "2026-05-01T12:00:00"},
            guided_formula={"time_calculation": time_calc}, saved_scope_overrides=saved_scope,
        )
    assert response.value == 30


@pytest.mark.asyncio
@pytest.mark.parametrize("end, saved, expected", [
    ("CURRENT_DATE + INTERVAL '12 hours'", False, (30, 60)),
    ("CURRENT_DATE + INTERVAL '12 hours'", True, (30, 60)),
    ("CURRENT_DATE + CAST(CURRENT_DATE + INTERVAL '12 hours' AS TIME)", False, (30, 60)),
    ("CAST(CURRENT_DATE + INTERVAL '12 hours' AS DATE)", False, (230, 460)),
    ("CURRENT_DATE - (CURRENT_DATE - CURRENT_DATE)", False, (230, 460)),
], ids=["timestamp", "saved-timestamp", "date-plus-time", "date-cast", "date-arithmetic"])
async def test_guided_expression_ends_bound_both_value_and_target(end, saved, expected):
    rows = [
        (datetime(2026, 5, 15, 8), 100, 100),
        (datetime(2026, 5, 15, 9), 20, 10),
        (datetime(2026, 5, 15, 12), 40, 20),
        (datetime(2026, 5, 15, 12, 0, 0, 1), 400, 200),
        (datetime(2026, 5, 16), 1000, 1000),
    ]
    saved_scope = None
    if saved:
        start_sql = "TIMESTAMP '2026-05-15T09:00:00'"
        end_sql = f"CAST(({end}) AS DATE) + INTERVAL '1 day'"
        predicates = [f'"{_TIME_COL}" >= {start_sql}', f'"{_TIME_COL}" < {end_sql}']
        saved_scope = {
            "half_open_time_window": True,
            "time_window_end_inclusive": False,
            "time_window_predicates": predicates,
            "where_clause": " AND ".join(predicates),
            "time_window_end_sql": end_sql,
        }
    async with _seeded_schema(rows, time_type="timestamp") as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR, saved_scope_overrides=saved_scope,
            guided_window={"preset": "custom_range", "start": "2026-05-15T09:00:00", "end": end},
            target_type="expression", target_expression='period_to_date(measure("base_amount"), "month")',
        )
    assert (response.value, response.target) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("decomposed", [False, True], ids=["scalar", "time-intelligence"])
@pytest.mark.parametrize("reduction,expected", [("first", 30), ("last", 70)])
async def test_guided_reduction_uses_the_time_fields_fiscal_year(decomposed, reduction, expected):
    rows = [
        (datetime(2026, 2, 12, 12), 0, 30),
        (datetime(2026, 4, 1, 12), 0, 20),
        (datetime(2026, 5, 15, 12), 0, 50),
    ]
    window = {"preset": "custom_range", "start": "2027-01-01", "end": "2027-05-15"} if decomposed else None
    formula = {"time_calculation": {"type": "lag", "grain": "year", "periods": 1}} if decomposed else None
    async with _seeded_schema(rows, time_type="timestamp") as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR, guided_window=window, guided_formula=formula,
            deployed_hierarchy={"calendar_type": "fiscal", "fiscal_year_start_month": 4},
            calc_agg_mode="semi_additive", at_grain="year", non_additive_agg=reduction,
            expression='measure("balance")' if not decomposed else 'lag(measure("balance"), literal(1), "year")',
            target_expression=None, target_type=None,
        )
    assert response.value == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("reduction", ["first", "last", None], ids=["first", "last", "moving-average"])
async def test_guided_this_year_uses_the_deployed_fiscal_year_for_value_and_target(reduction):
    rows = [
        (datetime(2026, 3, 31, 23, 59, 59, 999999), 900, 900),
        (datetime(2026, 4, 1), 7, 20),
        (datetime(2027, 3, 31, 23, 59, 59, 999999), 11, 50),
        (datetime(2027, 4, 1), 800, 800),
    ]
    formula = (
        {"type": "moving_average", "grain": "year", "window_size": 2}
        if reduction is None else None
    )
    async with _seeded_schema(rows, time_type="timestamp") as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR, guided_window={"preset": "this_year"}, guided_formula=formula,
            deployed_hierarchy={"calendar_type": "fiscal", "fiscal_year_start_month": 4},
            calc_agg_mode="semi_additive" if reduction else "automatic",
            at_grain="year" if reduction else None, non_additive_agg=reduction,
            target_type="expression", target_expression='measure("base_amount")',
        )
    assert (response.value, response.target) == (70, 18)


def _date_surface_for_probes(probe, model_id, version_id, candidates):
    async def bound_field_surface(_model_id, _current_user, *, persona_id, **_kwargs):
        verdicts = await probe(
            statements=[f'SELECT "{name}" FROM "{_SLUG}" LIMIT 0' for name in candidates],
            persona_id=persona_id,
        )
        return {
            "model_id": str(model_id), "deployed_version_id": str(version_id),
            "persona_id": persona_id, "fact_group_id": None,
            "dimensions": [str(dim_id) for dim_id, present in zip(candidates.values(), verdicts, strict=True)
                           if present],
            "measures": [], "hierarchies": [], "columns": [], "user_defined_attributes": [], "targets": [],
        }

    return bound_field_surface


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [
    "published-settings", "relative-filter", "date-conflict", "edit-date", "date-designation",
    "relative-date-scope", "relative-date-designation", "moving-average-edit", "edit-scoring",
    "edit-share", "edit-rank", "edit-sla-threshold",
    "annual-sparkline", "annual-inner-grain", "unsupported-inner-grain", "prior-period-reduction",
    "window-without-dimension", "custom-relative-filter", "undated-reduced-trend",
    "registered-fiscal", "registered-retail", "registered-fiscal-conflicting-default",
    "formula-published-settings", "parameter-expression-filter", "range-expression-filter",
])
async def test_guided_fiscal_scope_across_saved_evaluation_and_preview(
    client, override_auth, monkeypatch, tenant_schema_pool, scenario,
):
    from shared.db.model_lock import acquire_model_definition_lock
    from sqlalchemy.exc import ProgrammingError

    from shared.db.models import (
        KPI, KPIVersion, CalendarTable, DataSource, Dimension, HierarchyDefinition, Measure,
        Model, ModelColumn, ModelParameter, ModelTable,
        ModelVersion, Persona, ProjectConnection, UserAccessBinding,
    )
    from shared.model_snapshot.serialiser import snapshot_model
    from src.api import _field_surface, kpis
    from src.auth import rbac
    from .test_versioning_consistency_db import _isolated_schema, _seed_model

    rows = [
        (datetime(2026, 3, 31, 23, 59), 1, 900),
        (datetime(2026, 4, 1), 1, 20),
        (datetime(2026, 12, 31, 23, 59), 2, 30),
        (datetime(2027, 1, 1), 2, 60),
        (datetime(2027, 3, 31, 23, 59), 1, 50),
        (datetime(2027, 4, 1), 1, 800),
    ]
    if scenario == "range-expression-filter":
        rows.extend([
            (datetime(2026, 4, 10), 1, 11),
            (datetime(2026, 5, 1), 1, 40),
            (datetime(2026, 5, 20), 1, 80),
        ])
    if scenario == "prior-period-reduction":
        rows = [
            (datetime(2025, 4, 1), 1, 10),
            (datetime(2025, 5, 1), 1, 30),
            *rows[1:],
        ]
    if scenario == "undated-reduced-trend":
        rows.append((None, 1, 7000))
    if scenario == "moving-average-edit":
        rows.append((datetime(2026, 3, 1), 2, 400))
    if scenario == "edit-scoring":
        rows = [
            (datetime(2026, 2, 1), 1, 120),
            (datetime(2026, 4, 1), 1, 80),
            (datetime(2026, 5, 1), 1, 100),
            (datetime(2026, 5, 1), 2, 800),
        ]
    if scenario == "edit-sla-threshold":
        rows = [
            (datetime(2026, 4, day), 1, Decimal(balance))
            for day, balance in enumerate(("0.45", "0.55", "0.6", "0.7"), start=1)
        ]
    invalid_date_scope = scenario in ("window-without-dimension", "custom-relative-filter")
    scoped_dates = scenario in ("date-conflict", "relative-date-scope")
    needs_other_date = scoped_dates or scenario == "edit-date"
    designation_check = scenario in ("date-designation", "relative-date-designation")
    registered_calendar = {
        "registered-fiscal": "fiscal",
        "registered-retail": "retail_445",
        "registered-fiscal-conflicting-default": "fiscal",
    }.get(scenario)
    edits_grouped_formula = scenario in ("edit-share", "edit-rank")
    parameter_filters = scenario in ("relative-filter", "parameter-expression-filter")
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _), _seeded_schema(
        rows, time_type="timestamp",
    ) as source:
        if needs_other_date:
            async with source.begin() as conn:
                await conn.execute(text(f'ALTER TABLE "{_SLUG}" ADD COLUMN other_date timestamp'))
                await conn.execute(text(f'UPDATE "{_SLUG}" SET other_date = "{_TIME_COL}"'))
                if scenario == "edit-date":
                    await conn.execute(text(f"""
                        UPDATE "{_SLUG}" SET other_date = other_date + INTERVAL '1 year'
                        WHERE balance = 20
                    """))
        async with factory() as db:
            model_id = await _seed_model(db)
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            project_id = model.project_id
            model.slug = _SLUG
            model.fiscal_year_start_month = 1 if registered_calendar else 4
            time_dim = Dimension(id=uuid.uuid4(), model_id=model_id, name=_TIME_COL, is_time_dim=True)
            measure = Measure(id=uuid.uuid4(), model_id=model_id, name="balance")
            db.add_all([time_dim, measure, UserAccessBinding(
                project_id=project_id, user_identity=override_auth.user_id, role="modeler", source="manual",
            )])
            definition = {
                "builder": "business_kpi", "version": 1,
                "formula": {"type": "single_measure", "measure_id": str(measure.id)},
                "time_window": {"dimension_id": str(time_dim.id), "preset": "this_year"},
            }
            if scenario == "edit-sla-threshold":
                definition["formula"].update(
                    type="exception_sla", sla_type="exception_count", comparator=">=", threshold_value=0.5,
                )
            if needs_other_date:
                other_date = Dimension(
                    id=uuid.uuid4(), model_id=model_id, name="other_date", is_time_dim=True,
                )
                other_date_id = other_date.id
                db.add(other_date)
            if scoped_dates:
                allowed = Persona(id=uuid.uuid4(), model_id=model_id, name="All dates", slug="all-dates")
                restricted = Persona(id=uuid.uuid4(), model_id=model_id, name="One date", slug="one-date")
                db.add_all([allowed, restricted])
            if designation_check or registered_calendar:
                connection = ProjectConnection(
                    id=uuid.uuid4(), project_id=project_id, display_name="Calendar source",
                    connection_type="postgresql", encrypted_credentials=b"fixture", config={},
                )
                data_source = DataSource(
                    id=uuid.uuid4(), model_id=model_id, project_connection_id=connection.id,
                    source_type="postgresql", display_name="Calendar source", config={},
                )
                table = ModelTable(
                    id=uuid.uuid4(), model_id=model_id, source_id=data_source.id,
                    table_type="fact", alias=_SLUG, display_name=_SLUG, physical_name=_SLUG,
                )
                column = ModelColumn(
                    id=uuid.uuid4(), model_table_id=table.id, column_name=_TIME_COL, data_type="timestamp",
                )
                for row in (connection, data_source, table, column):
                    db.add(row)
                    await db.flush()
                time_dim.source_column_id = column.id
                if registered_calendar:
                    registration = CalendarTable(
                        id=uuid.uuid4(), data_source_id=data_source.id, table_name=table.physical_name,
                        dialect="postgresql", date_column=column.column_name,
                        calendar_type=registered_calendar, fiscal_year_start_month=4,
                    )
                    db.add(registration)
                    await db.flush()
                    table.calendar_table_id = registration.id
                    default_date_id = column.id
                    if scenario != "registered-fiscal-conflicting-default":
                        other_column = ModelColumn(
                            id=uuid.uuid4(), model_table_id=table.id, column_name="other_date", data_type="timestamp",
                        )
                        db.add(other_column)
                        default_date_id = other_column.id
                    db.add(HierarchyDefinition(
                        model_id=model_id, name="Default date hierarchy", type="date_embedded",
                        calendar_type="standard", is_default_time=True, date_config={
                            "source_attribute_id": str(default_date_id),
                            "source_attribute_source": "physical_column",
                        },
                    ))
            if scenario in ("date-conflict", "date-designation"):
                definition["formula"].update(type="moving_average", grain="year", window_size=2)
            if scenario in ("relative-date-scope", "relative-date-designation"):
                definition.pop("time_window")
                definition["filters"] = [{
                    "dimension_id": str(time_dim.id), "mode": "relative",
                    "operator": "eq", "values": ["this_year"],
                }]
            if scenario == "prior-period-reduction":
                definition["target"] = {
                    "type": "expression", "expression": 'prior_period(sum(measure("balance")), "year")',
                }
            if edits_grouped_formula or parameter_filters or scenario in ("moving-average-edit", "edit-scoring"):
                group = Dimension(id=uuid.uuid4(), model_id=model_id, name="base_amount")
                db.add(group)
            if edits_grouped_formula:
                definition["formula"].update(
                    type="share_rank", by_dimension_id=str(group.id),
                    share_type="share_of_total" if scenario == "edit-share" else "rank",
                )
                definition["filters"] = [
                    {"dimension_id": str(group.id), "operator": "eq", "values": [1]},
                ]
            if parameter_filters:
                db.add(ModelParameter(
                    model_id=model_id, name="@bucket", param_type="number", default_value=1,
                ))
                definition["filters"] = [
                    {"dimension_id": str(time_dim.id), "mode": "relative",
                     "operator": "eq", "values": ["this_year"]},
                    {"dimension_id": str(group.id), "mode": "parameter",
                     "operator": "eq", "parameter_name": "@bucket", "default_value": 1},
                ]
            if scenario == "parameter-expression-filter":
                # Before 1 January 2027 at the pinned date of 15 May 2026.
                definition["filters"].append({
                    "dimension_id": str(time_dim.id), "mode": "expression",
                    "operator": "lt", "values": ["CURRENT_DATE + INTERVAL '231 days'"],
                })
            if scenario == "range-expression-filter":
                definition.pop("time_window")
                definition["target"] = {"type": "prior_period", "period": "month"}
                db.add(ModelParameter(
                    model_id=model_id, name="@dates", param_type="date_range",
                    default_value={"from": "2026-05-01", "to": "2026-05-31"},
                ))
                definition["filters"] = [
                    {"dimension_id": str(time_dim.id), "mode": "expression",
                     "operator": "lt", "values": ["CURRENT_DATE"]},
                    {"dimension_id": str(time_dim.id), "mode": "parameter",
                     "operator": "between", "parameter_name": "@dates",
                     "default_value": ["2026-05-01", "2026-05-31"]},
                ]
            if invalid_date_scope or scenario == "undated-reduced-trend":
                definition["time_window"].pop("preset")
            await db.flush()
            data = {"business_definition": definition}
            if scenario == "range-expression-filter":
                data["time_dimension_id"] = time_dim.id
            if scenario == "moving-average-edit":
                definition.pop("time_window")
                definition["formula"].update(type="moving_average", grain="year", window_size=2)
                data["time_dimension_id"] = time_dim.id
            if scenario == "edit-scoring":
                definition["time_window"]["preset"] = "this_month"
                definition["target"] = {"type": "prior_period"}
                data.update(
                    trend_period="quarter", direction="lower_is_better",
                    presentation_meta={"bands": [
                        {"label": "Over budget", "status": -1, "color": "#F44336", "min": None, "max": 1.1},
                        {"label": "Within budget", "status": 1, "color": "#4CAF50", "min": 1.1, "max": None},
                    ]},
                )
            await kpis._validate_and_compile_business_definition(db, model_id, data)
            definition = data["business_definition"]
            if scenario == "window-without-dimension":
                definition["time_window"] = {"preset": "this_year"}
            elif scenario == "custom-relative-filter":
                definition["filters"] = [{
                    "dimension_id": str(time_dim.id), "mode": "relative",
                    "operator": "eq", "values": ["custom_range"],
                }]
            if scenario == "formula-published-settings":
                data = {"expression": 'period_to_date(measure("balance"), "year")', "time_dimension_id": time_dim.id}
            aggregate = {}
            if scenario in ("annual-inner-grain", "unsupported-inner-grain", "prior-period-reduction"):
                aggregate = {
                    "calc_agg_mode": "aggregate_of_aggregate",
                    "inner_agg": "sum", "outer_agg": "avg",
                    "inner_grain": {
                        "annual-inner-grain": "year",
                        "unsupported-inner-grain": "week",
                        "prior-period-reduction": "month",
                    }[scenario],
                }
            kpi_id = uuid.uuid4()
            db.add(KPI(id=kpi_id, model_id=model_id, name="Fiscal balance", is_deployed=True, **data, **aggregate))
            await db.flush()
            if scenario == "date-conflict":
                db.add(KPIVersion(
                    kpi_id=kpi_id, version_number=1, snapshot={
                        "business_definition": data["business_definition"],
                        "time_dimension_id": str(other_date_id),
                    },
                ))
            if not edits_grouped_formula and scenario not in (
                "edit-date", "moving-average-edit", "edit-scoring", "edit-sla-threshold",
            ):
                version = ModelVersion(
                    model_id=model_id, version_number=1, created_by="test",
                    snapshot_json=await snapshot_model(model_id, db),
                )
                db.add(version)
                await db.flush()
                model.deployed_version_id = version.id
            await db.commit()

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        apply_parameters = None
        if parameter_filters or scenario == "range-expression-filter":
            from pathlib import Path
            from runpy import run_path

            resolver = Path(__file__).resolve().parents[3] / "query-router/src/params/resolver.py"
            apply_parameters = run_path(str(resolver))["apply_parameters"]

        async def bind_parameters(sql):
            if apply_parameters is None:
                return sql
            return await apply_parameters(
                model_id=str(model_id), sql=sql, db=None,
                session_vars=kpis._kpi_session_vars.get(), persona_filters=None,
                deployed_params=version.snapshot_json["model_parameters"],
            )

        async def probe(*, statements, persona_id=None, **_kwargs):
            verdicts = []
            async with source.begin() as conn:
                if scoped_dates and persona_id == str(restricted.id):
                    await conn.execute(text(
                        f'CREATE TEMP VIEW "{_SLUG}" AS '
                        f'SELECT other_date, balance, base_amount FROM "{_SLUG}"'
                    ))
                    await conn.execute(text("SET LOCAL search_path TO pg_temp"))
                for statement in statements:
                    try:
                        async with conn.begin_nested():
                            await conn.execute(text("EXPLAIN " + _pin_today(await bind_parameters(statement))))
                    except ProgrammingError as exc:
                        assert exc.orig.sqlstate == "42703"
                        verdicts.append(False)
                    else:
                        verdicts.append(True)
                if scoped_dates and persona_id == str(restricted.id):
                    await conn.execute(text(f'DROP VIEW pg_temp."{_SLUG}"'))
            return verdicts

        async def bind_one(*, sql, **kwargs):
            return (await probe(statements=[sql], **kwargs))[0]

        execute = kpis._execute_via_router

        async def execute_on_source(_model_id, sql, _bearer, **_kwargs):
            if kpis._kpi_dry_run_sql.get() is not None:
                return await execute(_model_id, sql, _bearer, **_kwargs)
            sql = await bind_parameters(sql)
            if scenario == "range-expression-filter" and "__kpi_reference_day" not in sql:
                # Advance the source after capture so a second clock reading
                # would admit the late May balance.
                sql = sql.replace("CURRENT_DATE", "DATE '2026-05-21'")
            async with source.connect() as conn:
                result = (await conn.execute(text(_pin_today(sql)))).mappings().all()
            return {"rows": [dict(row) for row in result]}

        monkeypatch.setattr(kpis, "get_tenant_db", tenant_db)
        monkeypatch.setattr(rbac, "get_tenant_db", tenant_db)
        monkeypatch.setattr(kpis, "probe_binds_batch", probe)
        monkeypatch.setattr(kpis, "probe_binds", bind_one)
        allowed_scope = {}
        if scoped_dates:
            allowed_scope = {"persona_id": str(allowed.id)}
            monkeypatch.setattr(_field_surface, "bound_field_surface", _date_surface_for_probes(
                probe, model_id, version.id, {_TIME_COL: time_dim.id, "other_date": other_date_id},
            ))
        monkeypatch.setattr(kpis, "_execute_via_router", execute_on_source)
        monkeypatch.setattr(kpis, "_kpi_outer_cache_allowed", AsyncMock(return_value=False))
        prefix = f"/api/v1/projects/{project_id}/models/{model_id}/kpis"

        async def check_saved(expected, session_vars=None, expected_refusal=None, expected_target=None, *, draft=False):
            scope = {"session_vars": session_vars} if session_vars else {}
            params = {**allowed_scope, "deployed_only": "false"} if draft else allowed_scope
            single = await client.post(f"{prefix}/{kpi_id}/evaluate", params=params, json=scope)
            batch = await client.post(
                f"{prefix}/evaluate-batch", params=params, json={"kpi_ids": [str(kpi_id)], **scope},
            )
            assert single.status_code == batch.status_code == 200, (single.text, batch.text)
            assert single.json()["value"] == expected, single.text
            assert batch.json()["results"][0]["value"] == expected, batch.text
            if expected_target is not None:
                assert Decimal(str(single.json()["target"])) == expected_target, single.text
                assert Decimal(str(batch.json()["results"][0]["target"])) == expected_target, batch.text
            if expected_refusal:
                assert expected_refusal in single.json()["status_label"]
                assert expected_refusal in batch.json()["results"][0]["status_label"]

        async def check_preview(expected, **fields):
            preview = await client.post(
                f"{prefix}/evaluate-adhoc", params=allowed_scope, json={"business_definition": definition, **fields},
            )
            assert preview.status_code == 200, preview.text
            assert preview.json()["value"] == expected, preview.text
            return preview.json()

        async def check_withheld():
            # Neither a deployed definition nor a saved draft can run without a valid date scope.
            for params in ({}, {"deployed_only": "false"}):
                single = await client.post(f"{prefix}/{kpi_id}/evaluate", params=params, json={})
                assert single.status_code == 404, single.text
                batch = await client.post(
                    f"{prefix}/evaluate-batch", params=params, json={"kpi_ids": [str(kpi_id)]},
                )
                assert batch.status_code == 200, batch.text
                result, = batch.json()["results"]
                assert result["kpi_id"] == str(kpi_id)
                assert result["withheld"] is True
                assert result["value"] is None
                assert result["status_label"] is None
                assert result["evaluation_failure_reason"] is None

        if invalid_date_scope:
            create = await client.post(prefix, json={"name": "Invalid date scope", "business_definition": definition})
            preview = await client.post(f"{prefix}/evaluate-adhoc", json={"business_definition": definition})
            for response in (create, preview):
                assert response.status_code == 400, response.text
            await check_withheld()
        elif scenario == "undated-reduced-trend":
            preview = await check_preview(
                800, calc_agg_mode="semi_additive", at_grain="day", non_additive_agg="last",
                trend_period="month", presentation_meta={"trend_sparkline_periods": 2},
            )
            assert preview["trend_series"] == [
                {"period": "2027-03-01 00:00:00", "value": 50},
                {"period": "2027-04-01 00:00:00", "value": 800},
            ]
        elif scenario == "annual-sparkline":
            await check_saved(160)
            preview = await check_preview(160, time_dimension=_TIME_COL, trend_period="year")
            assert preview["trend_series"] == [{"period": "2026-04-01 00:00:00", "value": 160}]
            preview = await check_preview(160, time_dimension=str(time_dim.id), trend_period="week")
            assert preview["trend_series"] is None
        elif scenario == "date-conflict":
            await check_saved(160)
            await check_preview(160, time_dimension=_TIME_COL)
            conflict = "Select the same date dimension for the KPI time window and calculation."
            create = await client.post(prefix, json={
                "name": "Conflicting date", "business_definition": definition,
                "time_dimension_id": str(other_date_id),
            })
            update = await client.patch(f"{prefix}/{kpi_id}", json={"time_dimension_id": str(other_date_id)})
            revert = await client.post(f"{prefix}/{kpi_id}/versions/1/revert")
            preview = await client.post(f"{prefix}/evaluate-adhoc", params=allowed_scope, json={
                "edit": {"kpi_id": str(kpi_id), "changes": {"business_definition": definition}},
                "time_dimension": "other_date",
            })
            for response in (create, update, revert, preview):
                assert response.status_code == 400, response.text
                assert response.json()["detail"] == conflict

            # The restricted caller can use its own date, while either form of
            # an unavailable date receives the same public response.
            scope = {"persona_id": str(restricted.id)}
            restricted_definition = {
                **definition, "time_window": {**definition["time_window"], "dimension_id": str(other_date.id)},
            }
            preview = await client.post(f"{prefix}/evaluate-adhoc", params=scope, json={
                "business_definition": restricted_definition, "time_dimension": "other_date",
            })
            assert preview.status_code == 200, preview.text
            assert preview.json()["value"] == 160
            responses = []
            for date_reference in (_TIME_COL, str(time_dim.id), "unknown_date", str(uuid.uuid4())):
                refused = await client.post(f"{prefix}/evaluate-adhoc", params=scope, json={
                    "business_definition": restricted_definition, "time_dimension": date_reference,
                })
                responses.append((refused.status_code, refused.json()))
            assert all(code == 403 and body == responses[0][1] for code, body in responses), responses
            for date_id in (time_dim.id, uuid.uuid4()):
                refused = await client.post(f"{prefix}/evaluate-adhoc", params=scope, json={
                    "edit": {"kpi_id": str(kpi_id), "changes": {
                        "business_definition": restricted_definition, "time_dimension_id": str(date_id),
                    }},
                })
                assert (refused.status_code, refused.json()) == responses[0]

            for date_id, preset, expected_status in (
                (other_date.id, "this_year", 200),
                (time_dim.id, "this_year", 403),
                (uuid.uuid4(), "today", 403),
            ):
                relative_only = {
                    "builder": "business_kpi", "version": 1,
                    "formula": {"type": "single_measure", "measure_id": str(measure.id)},
                    "filters": [{"dimension_id": str(date_id), "mode": "relative",
                                 "operator": "eq", "values": [preset]}],
                }
                preview = await client.post(f"{prefix}/evaluate-adhoc", params=scope, json={
                    "edit": {"kpi_id": str(kpi_id), "changes": {
                        "business_definition": relative_only, "time_dimension_id": None,
                    }},
                })
                assert preview.status_code == expected_status, preview.text
                if expected_status == 200:
                    assert preview.json()["value"] == 160
                else:
                    assert preview.json() == responses[0][1]

            async with factory() as db:
                await acquire_model_definition_lock(db, model_id)
                kpi = await db.get(KPI, kpi_id)
                kpi.time_dimension_id = other_date_id
                await db.flush()
                model = await db.get(Model, model_id)
                version = ModelVersion(
                    model_id=model_id, version_number=2, created_by="test",
                    snapshot_json=await snapshot_model(model_id, db),
                )
                db.add(version)
                await db.flush()
                model.deployed_version_id = version.id
                model.deploy_epoch += 1
                await db.commit()
            await check_saved(None, expected_refusal=conflict)
            for persona, expected_ids in ((allowed, [str(kpi_id)]), (restricted, [])):
                catalogue = await client.get(prefix, params={"persona_id": str(persona.id), "deployed_only": "true"})
                assert catalogue.status_code == 200, catalogue.text
                assert [row["id"] for row in catalogue.json()] == expected_ids
        elif scenario == "moving-average-edit":
            # Bucket 1 contributes 900 in the prior fiscal year and 20 + 50 in the current year.
            replacement = {**definition, "filters": [
                {"dimension_id": str(group.id), "operator": "eq", "values": [1]},
            ]}
            fiscal_window = {
                **replacement, "time_window": {"dimension_id": str(time_dim.id), "preset": "this_year"},
            }
            path = f"{prefix}/{kpi_id}"
            for changes, expected in (
                ({"business_definition": replacement}, 485),
                ({"business_definition": fiscal_window, "expression": "literal(30)"}, 30),
                ({"expression": 'prior_period(measure("balance"), "year")'}, 900),
            ):
                previewed = await client.post(f"{prefix}/evaluate-adhoc", json={
                    "edit": {"kpi_id": str(kpi_id), "changes": changes},
                })
                assert previewed.status_code == 200, previewed.text
                assert previewed.json()["value"] == expected, previewed.text
                saved = await client.patch(path, json=changes)
                assert saved.status_code == 200, saved.text
                assert saved.json()["time_dimension_id"] == str(time_dim.id)
                await check_saved(expected, draft=True)

            for version_number, expected in ((2, 30), (1, 485)):
                restored = await client.post(f"{path}/versions/{version_number}/revert")
                assert restored.status_code == 200, restored.text
                await check_saved(expected, draft=True)
        elif scenario == "edit-sla-threshold":
            old_expression = data["expression"]
            for threshold, expression, expected in (
                (0.6, old_expression.replace("literal(0.5)", "literal(0.50)"), 2),
                # The exact override counts only 0.7. Rounding would count
                # 0.6 as well, while the replacement guided threshold counts neither.
                (0.8, old_expression.replace("literal(0.5)", "literal(0.60000000000000001)"), 1),
            ):
                changes = {
                    "business_definition": {
                        **definition, "formula": {**definition["formula"], "threshold_value": threshold},
                    },
                    "expression": expression,
                }
                previewed = await client.post(f"{prefix}/evaluate-adhoc", json={
                    "edit": {"kpi_id": str(kpi_id), "changes": changes},
                })
                saved = await client.patch(f"{prefix}/{kpi_id}", json=changes)
                assert previewed.status_code == saved.status_code == 200, (previewed.text, saved.text)
                assert previewed.json()["value"] == expected, previewed.text
                await check_saved(expected, draft=True)
        elif edits_grouped_formula:
            # The fiscal window contains 70 for bucket 1 and 90 for bucket 2.
            # Bucket 1 therefore holds 70/160 of the total and ranks second.
            formatted = data["expression"].replace("(", "( ").replace(")", " )")
            changes_and_values = [
                ({"expression": formatted}, 0.4375 if scenario == "edit-share" else 2),
            ]
            if scenario == "edit-share":
                # An echoed formula can arrive with a replacement guided definition.
                rank_definition = {**definition, "formula": {**definition["formula"], "share_type": "rank"}}
                changes_and_values.append(({
                    "business_definition": rank_definition, "expression": f"({formatted})",
                }, 2))
            changes_and_values.append(({"expression": 'sum(measure("balance"))'}, 70))
            for changes, expected in changes_and_values:
                previewed = await client.post(f"{prefix}/evaluate-adhoc", json={
                    "edit": {"kpi_id": str(kpi_id), "changes": changes},
                })
                assert previewed.status_code == 200, previewed.text
                assert previewed.json()["value"] == expected, previewed.text
                saved = await client.patch(f"{prefix}/{kpi_id}", json=changes)
                assert saved.status_code == 200, saved.text
                if "business_definition" not in changes:
                    assert saved.json()["expression"] == changes["expression"]
                await check_saved(expected, draft=True)
        elif scenario == "edit-date":
            path = f"{prefix}/{kpi_id}"

            async def preview(changes):
                return await client.post(f"{prefix}/evaluate-adhoc", json={
                    "edit": {"kpi_id": str(kpi_id), "changes": changes},
                })

            for date_id, status in ((other_date_id, 400), (uuid.uuid4(), 422)):
                changes = {"time_dimension_id": str(date_id)}
                previewed = await preview(changes)
                refused = await client.patch(path, json=changes)
                assert previewed.status_code == refused.status_code == status, (previewed.text, refused.text)
                assert previewed.json() == refused.json()

            changes = {
                "time_dimension_id": str(other_date_id),
                "business_definition": {
                    **definition, "time_window": {**definition["time_window"], "dimension_id": str(other_date_id)},
                },
            }
            previewed = await preview(changes)
            assert previewed.status_code == 200, previewed.text
            saved = await client.patch(path, json=changes)
            assert saved.status_code == 200, saved.text
            assert saved.json()["time_dimension_id"] == str(other_date_id)
            evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
            assert evaluated.status_code == 200, evaluated.text
            assert previewed.json()["value"] == evaluated.json()["value"] == 140
        elif scenario == "edit-scoring":
            path = f"{prefix}/{kpi_id}"
            replacement = {**definition, "filters": [
                {"dimension_id": str(group.id), "operator": "eq", "values": [1]},
            ]}
            updated_bands = [
                {"label": "Below stretch goal", "status": -1, "color": "#F44336", "min": None, "max": 1.2},
                {"label": "Met stretch goal", "status": 1, "color": "#4CAF50", "min": 1.2, "max": None},
            ]
            for changes, top_level, direction, expected in (
                ({"business_definition": replacement}, {}, "lower_is_better", (100, 120, 1, "Within budget")),
                (
                    {
                        "trend_period": "month", "direction": "higher_is_better",
                        "presentation_meta": {"bands": updated_bands},
                    },
                    {"trend_period": "quarter", "direction": "lower_is_better",
                     "presentation_meta": data["presentation_meta"]},
                    "higher_is_better",
                    (100, 80, 1, "Met stretch goal"),
                ),
                (
                    {"business_definition": {**replacement, "direction": "lower_is_better"}},
                    {"direction": "higher_is_better"},
                    "lower_is_better",
                    (100, 80, -1, "Below stretch goal"),
                ),
            ):
                preview = await client.post(f"{prefix}/evaluate-adhoc", json={
                    **top_level, "edit": {"kpi_id": str(kpi_id), "changes": changes},
                })
                assert preview.status_code == 200, preview.text
                assert preview.json()["compiled_scope"]["direction"] == direction
                saved = await client.patch(path, json=changes)
                assert saved.status_code == 200, saved.text
                evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
                assert evaluated.status_code == 200, evaluated.text
                for response in (preview, evaluated):
                    result = response.json()
                    assert (result["value"], result["target"], result["status"], result["status_label"]) == expected
        elif scenario == "relative-date-scope":
            async with factory() as db:
                await acquire_model_definition_lock(db, model_id)
                model = await db.get(Model, model_id)
                model.fiscal_year_start_month = 1
                await db.commit()
            await check_preview(160)
            scope = {"persona_id": str(restricted.id)}
            for preset in ("this_year", "today"):
                responses = []
                for dimension_id in (other_date.id, time_dim.id, uuid.uuid4()):
                    request = {**definition, "filters": [{
                        **definition["filters"][0], "dimension_id": str(dimension_id), "values": [preset],
                    }]}
                    response = await client.post(
                        f"{prefix}/evaluate-adhoc", params=scope, json={"business_definition": request},
                    )
                    responses.append(response)
                visible, withheld, unknown = responses
                assert visible.status_code == 200, visible.text
                if preset == "this_year":
                    assert visible.json()["value"] == 160
                assert withheld.status_code == unknown.status_code == 403
                assert withheld.json() == unknown.json()
        elif designation_check:
            date_fields = {"time_dimension": _TIME_COL} if scenario == "date-designation" else {}
            await check_saved(160)
            await check_preview(160, **date_fields)
            async with factory() as db:
                await acquire_model_definition_lock(db, model_id)
                dim = await db.get(Dimension, time_dim.id)
                dim.is_time_dim = False
                model = await db.get(Model, model_id)
                await db.flush()
                version = ModelVersion(
                    model_id=model_id, version_number=2, created_by="test",
                    snapshot_json=await snapshot_model(model_id, db),
                )
                db.add(version)
                await db.flush()
                model.deployed_version_id = version.id
                model.deploy_epoch += 1
                await db.commit()
            create = await client.post(prefix, json={"name": "Timestamp KPI", "business_definition": definition})
            patch_fields = (
                {"time_dimension_id": str(time_dim.id)} if scenario == "date-designation"
                else {"business_definition": definition}
            )
            update = await client.patch(f"{prefix}/{kpi_id}", json=patch_fields)
            preview = await client.post(f"{prefix}/evaluate-adhoc", json={
                "business_definition": definition, **date_fields,
            })
            for response in (create, update, preview):
                assert response.status_code == 400, response.text
                assert "marked as a time dimension" in response.json()["detail"]
            await check_withheld()
        elif registered_calendar:
            if registered_calendar == "fiscal":
                await check_saved(160)
                await check_saved(160, draft=True)
                await check_preview(160)
                if scenario == "registered-fiscal-conflicting-default":
                    async with factory() as db:
                        await acquire_model_definition_lock(db, model_id)
                        draft_table = await db.get(ModelTable, table.id)
                        draft_table.calendar_table_id = None
                        await db.commit()
                    monkeypatch.setattr(_field_surface, "bound_field_surface", _date_surface_for_probes(
                        probe, model_id, version.id, {_TIME_COL: time_dim.id},
                    ))
                    path = f"{prefix}/evaluate-adhoc"
                    expression = 'period_to_date(measure("balance"), "year")'
                    pin = {"expected_deployed_version_id": str(version.id)}
                    for reference in (_TIME_COL, str(time_dim.id)):
                        request = {"expression": expression, "target_expression": expression, "time_dimension": reference}
                        draft = await client.post(path, json=request)
                        assert draft.status_code == 200, draft.text
                        assert draft.json()["value"] == 920
                        assert draft.json()["target"] == 920
                        published = await client.post(path, params=pin, json=request)
                        assert published.status_code == 200, published.text
                        assert published.json()["value"] == 20
                        assert published.json()["target"] == 20

                    async def deploy_during_preview(*args, **kwargs):
                        result = await execute_on_source(*args, **kwargs)
                        if kpis._kpi_dry_run_sql.get() is None:
                            async with factory() as db:
                                await acquire_model_definition_lock(db, model_id)
                                deployed = await db.get(Model, model_id)
                                deployed.deploy_epoch += 1
                                await db.commit()
                        return result

                    monkeypatch.setattr(kpis, "_execute_via_router", deploy_during_preview)
                    restarted = await client.post(path, params=pin, json=request)
                    assert restarted.status_code == 409, restarted.text
            else:
                reason = "year boundaries require declared retail_445 period levels"
                await check_saved(None, expected_refusal=reason)
                await check_saved(None, expected_refusal=reason, draft=True)
                preview = await client.post(f"{prefix}/evaluate-adhoc", json={"business_definition": definition})
                assert preview.status_code == 400, preview.text
                assert reason in preview.json()["detail"]
        elif scenario == "annual-inner-grain":
            await check_saved(160)
            preview = await check_preview(160, trend_period="year", **aggregate)
            assert preview["trend_series"] == [{"period": "2026-04-01 00:00:00", "value": 160}]
            preview = await check_preview(160, trend_period="week", **aggregate)
            assert preview["trend_series"] is None
        elif scenario == "prior-period-reduction":
            await check_saved(40, expected_target=20)
            preview = await check_preview(40, **aggregate)
            assert Decimal(str(preview["target"])) == 20
        elif scenario == "unsupported-inner-grain":
            await check_saved(None, expected_refusal="week boundaries require declared fiscal period levels")
            preview = await client.post(f"{prefix}/evaluate-adhoc", json={"business_definition": definition, **aggregate})
            assert preview.status_code == 400, preview.text
            assert "week boundaries require declared fiscal period levels" in preview.json()["detail"]
        elif scenario == "range-expression-filter":
            # May 20 is inside each range but after the source day. April 1
            # drops out of both the value and the prior-month target on edit.
            for start, value, target in (("2026-04-01", 71, 31), ("2026-04-05", 51, 11)):
                variables = {"app.dates": f"{start}..2026-05-31"}
                preview = await check_preview(value, session_vars=variables, time_dimension=_TIME_COL)
                assert Decimal(str(preview["target"])) == target
                await check_saved(value, variables, expected_target=target)
            inverted = {"app.dates": "2026-05-31..2026-04-01"}
            refused = await check_preview(None, session_vars=inverted, time_dimension=_TIME_COL)
            assert refused["evaluation_failed"]
            await check_saved(None, inverted, expected_refusal="reference time")
            await check_preview(40, time_dimension=_TIME_COL)
        elif scenario == "parameter-expression-filter":
            # Bucket 1 keeps 20 and drops 50 (31 March 2027); bucket 2 keeps
            # 30 and drops 60 (1 January 2027).
            await check_saved(20)
            await check_preview(20)
            await check_saved(30, {"app.bucket": "2"})
        elif scenario == "relative-filter":
            await check_saved(70)
            await check_preview(70)
            await check_saved(90, {"app.bucket": "2"})
            async with factory() as db:
                await acquire_model_definition_lock(db, model_id)
                kpi = await db.get(KPI, kpi_id)
                snapshot = kpis._kpi_snapshot_dict(kpi)
                snapshot["business_definition"] = {**definition, "filters": [
                    {**definition["filters"][0], "dimension_id": str(group.id)},
                ]}
                db.add(KPIVersion(kpi_id=kpi_id, version_number=1, snapshot=snapshot))
                await db.commit()
            refused = await client.post(f"{prefix}/{kpi_id}/versions/1/revert")
            assert refused.status_code == 400, refused.text
            assert "marked as a time dimension" in refused.json()["detail"]
            async with factory() as db:
                assert (await db.get(KPI, kpi_id)).business_definition["filters"] == definition["filters"]
        else:
            # A formula KPI on a date with no declared calendar follows the
            # published fiscal year: April gives 20 to date, January 920.
            formula = scenario == "formula-published-settings"
            published, edited = (20, 920) if formula else (160, 950)
            preview_fields = {
                "business_definition": None, "expression": data["expression"], "time_dimension": _TIME_COL,
            } if formula else {}
            await check_saved(published)
            async with factory() as db:
                await acquire_model_definition_lock(db, model_id)
                model = await db.get(Model, model_id)
                model.fiscal_year_start_month = 1
                await db.commit()
            await check_saved(published)
            await check_preview(edited, **preview_fields)
            async with factory() as db:
                await acquire_model_definition_lock(db, model_id)
                model = await db.get(Model, model_id)
                version = ModelVersion(
                    model_id=model_id, version_number=2, created_by="test",
                    snapshot_json=await snapshot_model(model_id, db),
                )
                db.add(version)
                await db.flush()
                model.deployed_version_id = version.id
                model.deploy_epoch += 1
                await db.commit()
            await check_saved(edited)


@pytest.mark.asyncio
async def test_last_period_uses_the_latest_dated_bucket():
    rows = [(None, 0, 900), (date(2026, 4, 10), 0, 10), (date(2026, 5, 15), 0, 20)]
    async with _seeded_schema(rows) as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR, at_grain="month", non_additive_agg="last",
            expression='measure("balance")', target_type=None, target_expression=None,
        )
    assert response.value == 20


@pytest.mark.asyncio
async def test_guided_reduction_refuses_a_calendar_that_needs_declared_levels():
    async with _seeded_schema() as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR, deployed_hierarchy={"calendar_type": "retail_445"},
            expression='measure("balance")', at_grain="year", target_expression=None, target_type=None,
        )
    assert response.value is None
    assert "retail_445 period levels" in response.status_label


@pytest.mark.asyncio
async def test_fiscal_target_uses_the_bound_date_fields_fiscal_year_start():
    rows = [
        (date(2026, 3, 31), 900, 900),
        (date(2026, 4, 1), 7, 20),
        (date(2026, 5, 15), 11, 30),
    ]
    async with _seeded_schema(rows) as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR,
            deployed_hierarchy={"calendar_type": "fiscal", "fiscal_year_start_month": 4},
            non_additive_agg="first",
            target_expression='fiscal_period_to_date(measure("base_amount"), "year")',
        )
    assert (response.value, response.target) == (30, 7)


@pytest.mark.asyncio
async def test_standalone_year_to_date_uses_the_published_fiscal_boundary():
    """Bug-15900: Time intelligence uses the field calendar without a reduction."""
    rows = [
        (date(2026, 3, 31), 0, 900),
        (date(2026, 4, 1), 0, 20),
        (date(2026, 5, 15), 0, 30),
    ]
    async with _seeded_schema(rows) as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR,
            deployed_hierarchy={"calendar_type": "fiscal", "fiscal_year_start_month": 4},
            expression='period_to_date(measure("balance"), "year")', at_grain=None,
            non_additive_agg=None, calc_agg_mode="automatic", target_type=None, target_expression=None,
        )
    assert response.value == 50


@pytest.mark.asyncio
@pytest.mark.parametrize(("expression", "period"), [
    (None, "ytd"),
    ('fiscal_period_to_date(measure("balance"), "year")', "ytd"),
    (None, "fiscal_ytd"),
], ids=["guided-ytd", "fiscal-formula", "guided-fiscal-ytd"])
@pytest.mark.parametrize(("start", "expected"), [("2026-01-01", 60), ("2026-04-01", 50)],
                         ids=["window-from-period-start", "window-starts-later"])
async def test_period_to_date_stops_at_the_source_date_inside_a_longer_window(expression, period, start, expected):
    """An authored window ending after the source's date never adds the rows
    dated after it (500 on the day after the anchor)."""
    overrides = {"expression": expression} if expression else {}
    async with _seeded_schema([(day, amount, amount) for day, amount, _ in _ROWS]) as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR,
            guided_formula={"time_calculation": {"type": "period_to_date", "period": period}},
            guided_window={"preset": "custom_range", "start": start, "end": "2026-12-31"},
            **overrides,
        )
    assert response.value == expected


@pytest.mark.parametrize(
    ("default_hierarchy", "expected"),
    [("standard", _EXPECTED_YTD_BASE_AMOUNT), ("fiscal", 50), (None, None), ("other-date", None)],
    ids=["standard-default", "fiscal-default", "ambiguous", "unrelated-default"],
)
async def test_guided_ytd_uses_default_hierarchy_for_its_published_date(default_hierarchy, expected):
    rivals = [{
        "calendar_type": "fiscal", "fiscal_year_start_month": 4,
        "is_default_time": default_hierarchy == "fiscal",
    }]
    if default_hierarchy == "other-date":
        rivals.append({
            "calendar_type": "standard", "is_default_time": True,
            "date_config": {"source_attribute_id": str(uuid.uuid4())},
        })
    async with _seeded_schema([(day, amount, amount) for day, amount, _ in _ROWS]) as engine:
        response, _ = await _evaluate_production_kpi(
            engine, anchor=_ANCHOR, guided_formula={
                "time_calculation": {"type": "period_to_date", "period": "ytd"},
            },
            deployed_hierarchy={"calendar_type": "standard", "is_default_time": default_hierarchy == "standard"},
            competing_hierarchies=rivals,
        )
    assert response.value == expected
    if expected is None:
        assert response.evaluation_failed is True
        assert "conflicting calendar rules" in response.status_label


@pytest.mark.parametrize(
    ("calendar", "expression", "at_grain", "target_expression", "denied_column", "window_preset"),
    [
        ("retail_445", 'measure("balance")', "year", None, _TIME_COL, None),
        ("retail_445", 'period_to_date(measure("balance"), "year")', None, None, _TIME_COL, None),
        ("iso_week", 'prior_period(moving_avg(measure("balance"), literal(2), "week"), "year")',
         None, None, _TIME_COL, None),
        ("hijri", 'lag(measure("balance"), literal(1), "year")', "year", None, "balance", None),
        (
            "iso_week", 'period_to_date(measure("balance"), "week")', "week",
            'prior_period(measure("base_amount"), "year")', "base_amount", None,
        ),
        (
            "iso_week", 'period_to_date(measure("balance"), "week")', "week",
            'fiscal_period_to_date(measure("base_amount"), "year")', "base_amount", None,
        ),
        ("iso_week", 'measure("balance")', "week", None, _TIME_COL, "this_year"),
    ],
    ids=["retail-value", "retail-standalone", "iso-nested", "hijri-value", "iso-year-target", "iso-fiscal-year-target", "iso-year-window"],
)
async def test_calendar_refusal_on_joined_fact_date_follows_persona_binding(
    client, override_auth, monkeypatch, tenant_schema_pool,
    calendar, expression, at_grain, target_expression, denied_column, window_preset,
):
    """Bug-15900: An unsupported date calendar refuses only its own calculation."""
    from sqlalchemy.exc import ProgrammingError

    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import (
        KPI, DataSource, Dimension, HierarchyDefinition, Measure, Model, ModelColumn,
        ModelTable, ModelVersion, Persona, ProjectConnection, UserAccessBinding,
    )
    from src.api import _field_surface, kpis
    from src.auth import rbac
    from .test_versioning_consistency_db import _isolated_schema, _seed_model

    rows = [
        (date(2026, 5, 8), 900, 900),
        (date(2026, 5, 14), 20, 10),
        (date(2026, 5, 15), 30, 30),
    ]
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _), _seeded_schema(rows) as source:
        async with factory() as db:
            model_id = await _seed_model(db)
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            model.slug = _SLUG
            project_id = model.project_id
            fact_date, alias_date, time_dim, balance, amount = (uuid.uuid4() for _ in range(5))
            kpi = KPI(model_id=model_id, name="Closing balance", is_deployed=True)
            allowed = Persona(model_id=model_id, name="All fields", slug="all-fields")
            restricted = Persona(model_id=model_id, name="Restricted fields", slug="restricted-fields")
            db.add_all([kpi, allowed, restricted, UserAccessBinding(
                project_id=project_id, user_identity=override_auth.user_id, role="viewer", source="manual",
            )])
            composite = consumer = None
            peer = None
            if at_grain is None:
                peer = KPI(model_id=model_id, name="Total balance", is_deployed=True, expression='measure("balance")')
                db.add(peer)
            if target_expression:
                composite = KPI(model_id=model_id, name="Composite balance", is_deployed=True)
                child = KPI(model_id=model_id, name="Weekly balance", is_deployed=True)
                consumer = KPI(model_id=model_id, name="Balance display", is_deployed=True)
                db.add_all([composite, child, consumer])
            if target_expression or window_preset or peer is not None:
                connection = ProjectConnection(
                    id=uuid.uuid4(), project_id=project_id, display_name="Calendar source",
                    connection_type="postgresql", encrypted_credentials=b"fixture", config={},
                )
                data_source = DataSource(
                    id=uuid.uuid4(), model_id=model_id, project_connection_id=connection.id,
                    source_type="postgresql", display_name="Calendar source", config={},
                )
                table = ModelTable(
                    id=uuid.uuid4(), model_id=model_id, source_id=data_source.id,
                    table_type="fact", alias=_SLUG, display_name=_SLUG, physical_name=_SLUG,
                )
                for row in (connection, data_source, table, ModelColumn(
                    id=fact_date, model_table_id=table.id, column_name=_TIME_COL, data_type="date",
                )):
                    db.add(row)
                    await db.flush()
                db.add_all([
                    Dimension(id=time_dim, model_id=model_id, name=_TIME_COL,
                              source_column_id=fact_date, is_time_dim=True),
                    HierarchyDefinition(
                        model_id=model_id, name="ISO calendar", type="date_embedded",
                        calendar_type=calendar, date_config={
                            "source_attribute_id": str(fact_date),
                            "source_attribute_source": "physical_column",
                        },
                    ),
                    Measure(id=balance, model_id=model_id, name="balance"),
                    Measure(id=amount, model_id=model_id, name="base_amount"),
                ])
            await db.flush()
            definition = {
                "id": str(kpi.id), "name": kpi.name, "kpi_type": "simple_measure",
                "expression": expression, "time_dimension_id": str(time_dim),
                "calc_agg_mode": "semi_additive" if at_grain else "automatic",
                "at_grain": at_grain, "non_additive_agg": "last" if at_grain else None,
                "target_expression": target_expression,
                "target_type": "expression" if target_expression else None,
            }
            if window_preset:
                business_definition = {
                    "builder": "business_kpi", "version": 1,
                    "formula": {"type": "single_measure", "measure_id": str(balance)},
                    "time_window": {"dimension_id": str(time_dim), "preset": window_preset},
                }
                data = {"business_definition": business_definition}
                await kpis._validate_and_compile_business_definition(db, model_id, data)
                definition["business_definition"] = data["business_definition"]
            definitions = [definition]
            if peer is not None:
                definitions.append({"id": str(peer.id), "name": peer.name, "expression": peer.expression})
            if composite is not None:
                definitions.extend([
                    {
                        **definition, "id": str(composite.id), "name": composite.name,
                        "kpi_type": "composite", "expression": None,
                    },
                    {
                        **definition, "id": str(child.id), "name": child.name,
                        "parent_kpi_id": str(composite.id), "target_expression": None,
                        "target_type": "static", "target_value": 20,
                    },
                    {
                        "id": str(consumer.id), "name": consumer.name, "kpi_type": "simple_measure",
                        "expression": 'coalesce(kpi("Composite balance"), literal(95))',
                    },
                ])
            version = ModelVersion(model_id=model_id, version_number=1, created_by="test", snapshot_json={
                "schema_version": 1,
                "dimensions": [{
                    "id": str(time_dim), "name": _TIME_COL, "is_time_dim": True,
                    "source_column_id": str(fact_date),
                }],
                "measures": [
                    {"id": str(balance), "name": "balance", "default_agg": "sum"},
                    {"id": str(amount), "name": "base_amount", "default_agg": "sum"},
                ],
                "joins": [{"left_column_id": str(fact_date), "right_column_id": str(alias_date)}],
                "hierarchies": [{
                    "id": str(uuid.uuid4()), "calendar_type": calendar,
                    "date_config": {
                        "source_attribute_id": str(alias_date),
                        "source_attribute_source": "physical_column",
                    },
                }],
                "kpis": definitions,
            })
            db.add(version)
            await db.flush()
            model.deployed_version_id = version.id
            await db.commit()

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        async def probe(*, statements, persona_id, **_):
            # Bind the production query against each persona's projected model.
            fields = [col for col in (_TIME_COL, "balance", "base_amount") if not (
                persona_id == str(restricted.id) and col == denied_column
            )]
            async with source.begin() as conn:
                await conn.execute(text(
                    f'CREATE TEMP VIEW "{_SLUG}" AS SELECT {", ".join(fields)} FROM "{_SLUG}"'
                ))
                verdicts = []
                for statement in statements:
                    try:
                        async with conn.begin_nested():
                            await conn.execute(text(f"EXPLAIN {statement}"))
                    except ProgrammingError as exc:
                        assert exc.orig.sqlstate == "42703"
                        verdicts.append(False)
                    else:
                        verdicts.append(True)
                await conn.execute(text(f'DROP VIEW pg_temp."{_SLUG}"'))
                return verdicts

        execute = kpis._execute_via_router

        async def probe_one(*, sql, **kwargs):
            return (await probe(statements=[sql], **kwargs))[0]

        async def execute_on_source(model_id, sql, bearer, **kwargs):
            if kpis._kpi_dry_run_sql.get() is not None:
                return await execute(model_id, sql, bearer, **kwargs)
            assert target_expression or peer is not None, "An unsupported value calculation reached the source"
            assert kwargs.get("persona_id") == str(allowed.id)
            async with source.connect() as conn:
                result = (await conn.execute(text(_pin_today(sql)))).mappings().all()
                return {"rows": [dict(row) for row in result]}

        monkeypatch.setattr(kpis, "get_tenant_db", tenant_db)
        monkeypatch.setattr(rbac, "get_tenant_db", tenant_db)
        monkeypatch.setattr(kpis, "probe_binds_batch", probe)
        monkeypatch.setattr(kpis, "probe_binds", probe_one)
        if window_preset or target_expression:
            monkeypatch.setattr(_field_surface, "bound_field_surface", _date_surface_for_probes(
                probe, model_id, version.id, {_TIME_COL: time_dim},
            ))
        monkeypatch.setattr(kpis, "_execute_via_router", execute_on_source)
        prefix = f"/api/v1/projects/{project_id}/models/{model_id}/kpis"
        allowed_scope = {"persona_id": str(allowed.id)}
        restricted_scope = {"persona_id": str(restricted.id)}
        allowed_ids = {str(kpi.id)}
        restricted_ids = set()
        if peer is not None:
            allowed_ids.add(str(peer.id))
            restricted_ids.add(str(peer.id))
        if composite is not None:
            allowed_ids.update((str(composite.id), str(child.id), str(consumer.id)))
            restricted_ids.add(str(child.id))
        for deployed_params in ({}, {"deployed_only": "true"}):
            visible = await client.get(prefix, params={**allowed_scope, **deployed_params})
            assert visible.status_code == 200, visible.text
            assert {row["id"] for row in visible.json()} == allowed_ids
            hidden = await client.get(prefix, params={**restricted_scope, **deployed_params})
            assert hidden.status_code == 200, hidden.text
            assert {row["id"] for row in hidden.json()} == restricted_ids

        detail = await client.get(f"{prefix}/{kpi.id}", params=allowed_scope)
        assert detail.status_code == 200, detail.text
        assert detail.json()["id"] == str(kpi.id)
        hidden = await client.get(f"{prefix}/{kpi.id}", params=restricted_scope)
        assert hidden.status_code == 404, hidden.text

        for refused_kpi in (kpi, composite, consumer) if composite is not None else (kpi,):
            for path, body in (
                (f"/{refused_kpi.id}/evaluate", None),
                ("/evaluate-batch", {"kpi_ids": [str(refused_kpi.id)]}),
            ):
                refused = await client.post(prefix + path, params=allowed_scope, json=body)
                assert refused.status_code == 200, refused.text
                result = refused.json()["results"][0] if body else refused.json()
                assert result["value"] is None
                assert result["status"] is None
                assert result["evaluation_failed"] is True
                assert result["evaluation_failure_reason"] == result["status_label"]
                assert f"{calendar} period levels" in result["status_label"]
                if target_expression:
                    assert result["target"] is None
                    assert "target" in result["status_label"]

                denied = await client.post(prefix + path, params=restricted_scope, json=body)
                if body:
                    assert denied.status_code == 200, denied.text
                    withheld = denied.json()["results"][0]
                    assert withheld["status_label"] is None
                    assert withheld["evaluation_failure_reason"] is None
                else:
                    assert denied.status_code == 404, denied.text

        if peer is not None:
            results = await client.post(prefix + "/evaluate-batch", params=allowed_scope, json={
                "kpi_ids": [str(kpi.id), str(peer.id)],
            })
            assert results.status_code == 200, results.text
            refused, supported = results.json()["results"]
            assert refused["evaluation_failed"] and refused["value"] is None
            assert not supported["evaluation_failed"] and supported["value"] == 940

        if window_preset:
            preview = {
                "business_definition": business_definition,
                "at_grain": at_grain, "non_additive_agg": "last", "calc_agg_mode": "semi_additive",
            }
            path = prefix + "/evaluate-adhoc"
            refused = await client.post(path, params=allowed_scope, json=preview)
            assert refused.status_code == 400, refused.text
            assert "year boundaries require declared iso_week period levels" in refused.json()["detail"]
            denied = await client.post(path, params=restricted_scope, json=preview)
            assert denied.status_code == 403, denied.text
        elif target_expression:
            preview = {
                "expression": expression, "time_dimension": _TIME_COL,
                "at_grain": at_grain, "non_additive_agg": "last", "calc_agg_mode": "semi_additive",
            }
            path = prefix + "/evaluate-adhoc"
            supported = await client.post(path, params=allowed_scope, json=preview)
            assert supported.status_code == 200, supported.text
            assert supported.json()["value"] == 40

            preview["target_expression"] = target_expression
            refused = await client.post(path, params=allowed_scope, json=preview)
            assert refused.status_code == 400, refused.text
            assert "target" in refused.json()["detail"]
            assert "year boundaries require declared iso_week period levels" in refused.json()["detail"]
            denied = await client.post(path, params=restricted_scope, json=preview)
            assert denied.status_code == 403, denied.text


class TestTargetLegKnownValues:
    """Bug-8569 — value and target must be computed under the SAME rules.

    The registry entry for Bug-8569 is a WRONG-NUMBERS item, and its guards
    asserted SQL SHAPE ("GROUP BY and LIMIT 1 appear in the target SQL"). A
    shape assertion cannot tell 30 from 1029: it passes for any query that
    happens to group and limit. This runs both legs against real rows.

    The KPI is an ordinary closing-balance scorecard: value = this month's
    closing balance, target = last month's. Without the shared reduction the
    target leg emits a plain per-period SUM, so the modeller sees 90 against a
    target of 1029 — attainment reads 9% instead of 300% and the RAG band
    inverts. The headline value is RIGHT and the verdict beside it is wrong,
    which is the harder failure to notice.

    Test escape: every Bug-8569 guard asserted argument lists or SQL shape;
    none compared two numbers. Guard: this class. Tier: T3 (wrong numbers,
    db-integration scope).
    """

    async def _evaluate(self, engine, **kpi_overrides):
        return await _evaluate_production_kpi(
            engine, anchor=_TARGET_LEG_ANCHOR, **kpi_overrides,
        )

    @pytest.mark.asyncio
    async def test_target_is_the_prior_periods_closing_balance_not_its_row_sum(self):
        async with _seeded_schema(_TARGET_LEG_ROWS) as engine:
            response, issued = await self._evaluate(engine)

        assert issued, "the evaluation must reach the router"
        assert response.value == _EXPECTED_VALUE_MARCH_CLOSING, (
            "the VALUE leg no longer serves March's closing balance: "
            f"{response.value}"
        )
        assert response.target == _EXPECTED_TARGET_FEBRUARY_CLOSING, (
            "the TARGET leg was computed WITHOUT the value leg's semi-additive "
            f"reduction: it returned {response.target} where February's "
            f"closing balance is {_EXPECTED_TARGET_FEBRUARY_CLOSING}. "
            f"{_UNREDUCED_FEBRUARY_ROW_SUM} is the un-reduced row sum — "
            "attainment reads 9% instead of 300% and the RAG band inverts "
            "(Bug-8569)"
        )
        assert response.target != _UNREDUCED_FEBRUARY_ROW_SUM

    @pytest.mark.asyncio
    async def test_the_row_sum_really_is_the_wrong_answer(self):
        """Control: the two figures genuinely differ in this data, so the
        assertion above is evidence rather than a coincidence."""
        async with _seeded_schema(_TARGET_LEG_ROWS) as engine:
            february_sum = await _scalar(
                engine,
                f'SELECT SUM("balance") FROM "{_SLUG}" '
                f'WHERE "{_TIME_COL}" >= DATE \'2026-02-01\' '
                f'AND "{_TIME_COL}" < DATE \'2026-02-15\'',
            )
        assert february_sum == _UNREDUCED_FEBRUARY_ROW_SUM
        assert february_sum != _EXPECTED_TARGET_FEBRUARY_CLOSING


# ---------------------------------------------------------------------------
# L7B-01 — carry_forward must reach the DECOMPOSED time-intelligence path
# ---------------------------------------------------------------------------

# A NULL day inside each period, between two days that have a value. Both the
# value period (March) and the target period (February) therefore have a gap,
# so the fill moves the two legs independently and neither figure can come out
# right by coincidence.
_L7B01_ROWS: list[tuple[date, float, float | None]] = [
    (date(2026, 2, 10), 0.0, 500.0),
    (date(2026, 2, 11), 0.0, None),   # the gap carry-forward must fill
    (date(2026, 2, 12), 0.0, 30.0),
    (date(2026, 3, 1), 0.0, 100.0),
    (date(2026, 3, 2), 0.0, None),    # the gap carry-forward must fill
    (date(2026, 3, 3), 0.0, 90.0),
]

# at_grain=day, non_additive_agg=avg. One bucket per day; AVG skips a NULL
# bucket, so the fill is what puts the carried value into the denominator.
#   value  (March)    unfilled (100 + 90) / 2       =  95.0
#                     filled   (100 + 100 + 90) / 3 =  96.666...
#   target (February) unfilled (500 + 30) / 2       = 265.0
#                     filled   (500 + 500 + 30) / 3 = 343.333...
_L7B01_VALUE_UNFILLED = 95.0
_L7B01_VALUE_FILLED = (100.0 + 100.0 + 90.0) / 3.0
_L7B01_TARGET_UNFILLED = 265.0
_L7B01_TARGET_FILLED = (500.0 + 500.0 + 30.0) / 3.0


def _island_col() -> str:
    """The fill scope's island column, read from the PRODUCER."""
    from src.kpi_compiler import _CARRY_FORWARD_ISLAND_COL

    return _CARRY_FORWARD_ISLAND_COL


class TestCarryForwardReachesTheDecomposedTimeIntelligencePath:
    """L7B-01 — the decomposed TI path must carry the fill into EVERY period.

    ``_evaluate_ti_decomposed`` builds one query per period and threads the
    KPI's semi-additive reduction into each of them. It threaded ``at_grain``
    and ``non_additive_agg`` and dropped ``carry_forward``, so a wizard-
    authorable KPI evaluated to a number computed under a configuration the
    modeller did not author — silently, on both legs.

    The predecessor of that threading REFUSED this shape outright
    (``if non_additive_agg or at_grain: return _GUARD_REFUSED``). Replacing an
    honest refusal with a silently unconfigured number is strictly worse, which
    is why every assertion below is on a VALUE rather than on the presence of
    the flag.

    Test escape: every carry-forward guard built a ``CompilerContext`` by hand,
    so none of them could see a field the production caller never put into the
    context IT builds. Guard: this class, which authors the KPI and drives
    ``_evaluate_single_kpi``. Tier: T3 (wrong numbers, db-integration scope).
    """

    _KPI = {
        "calc_agg_mode": "semi_additive",
        "at_grain": "day",
        "non_additive_agg": "avg",
        "expression": 'period_to_date(measure("balance"), "month")',
        "target_expression": 'prior_period(measure("balance"), "month")',
    }

    @pytest.mark.asyncio
    async def test_both_legs_apply_the_authored_carry_forward(self):
        async with _seeded_schema(_L7B01_ROWS) as engine:
            carried, carried_sql = await _evaluate_production_kpi(
                engine, anchor=_TARGET_LEG_ANCHOR,
                carry_forward=True, **self._KPI,
            )
            plain, _ = await _evaluate_production_kpi(
                engine, anchor=_TARGET_LEG_ANCHOR,
                carry_forward=False, **self._KPI,
            )

        # Control: the two configurations genuinely differ in this data, so
        # the assertions below are evidence about the FILL.
        assert plain.value == pytest.approx(_L7B01_VALUE_UNFILLED)
        assert plain.target == pytest.approx(_L7B01_TARGET_UNFILLED)

        assert carried.value == pytest.approx(Decimal(str(_L7B01_VALUE_FILLED))), (
            "the VALUE leg ignored the authored carry_forward: it returned "
            f"{carried.value} where the filled March average is "
            f"{_L7B01_VALUE_FILLED}. {_L7B01_VALUE_UNFILLED} is the figure a "
            "dropped fill produces (L7B-01)"
        )
        assert carried.target == pytest.approx(Decimal(str(_L7B01_TARGET_FILLED))), (
            "the TARGET leg ignored the authored carry_forward: it returned "
            f"{carried.target} where the filled February average is "
            f"{_L7B01_TARGET_FILLED}. {_L7B01_TARGET_UNFILLED} is the figure a "
            "dropped fill produces (L7B-01)"
        )

        assert any(_island_col() in sql for sql in carried_sql), (
            "no per-period query carried the fill scope; the decomposed path "
            f"emitted: {carried_sql}"
        )

    @pytest.mark.asyncio
    async def test_carry_forward_alone_still_reduces_per_period(self):
        """``carry_forward`` with NEITHER semi-additive half set, on the
        decomposed path.

        ``compile_expression`` routes this shape through the bucketed builder
        using its documented half-configuration (bucket by the KPI's own time
        column, reduce with ``last``). The per-period query must take the same
        branch, or the number a modeller sees for a carry-forward KPI depends
        on whether its expression happens to carry time intelligence.
        """
        async with _seeded_schema(_L7B01_ROWS) as engine:
            response, issued = await _evaluate_production_kpi(
                engine, anchor=_TARGET_LEG_ANCHOR,
                calc_agg_mode="automatic",
                at_grain=None, non_additive_agg=None, carry_forward=True,
                expression='period_to_date(measure("balance"), "month")',
                target_expression='prior_period(measure("balance"), "month")',
            )
            march_row_sum = await _scalar(
                engine,
                f'SELECT SUM("balance") FROM "{_SLUG}" '
                f'WHERE "{_TIME_COL}" >= DATE \'2026-03-01\'',
            )

        # Bucketed by the KPI's own time column and reduced with ``last``:
        # March closes at 90, February at 30.
        assert response.value == pytest.approx(90.0), (
            f"the per-period query served {response.value}; {march_row_sum} is "
            "the un-reduced per-period SUM the bucketed builder exists to "
            "prevent (L7B-01)"
        )
        assert response.target == pytest.approx(30.0)
        assert any(_island_col() in sql for sql in issued), (
            f"no per-period query carried the fill scope: {issued}"
        )

    @pytest.mark.asyncio
    async def test_the_fill_cannot_reach_outside_the_period_window(self):
        """The documented boundary of the decomposed shape.

        Each per-period query receives its own window as ``where_clause``, so
        the fill orders over the rows INSIDE that window only. February's 500
        can never carry into March, and a leading NULL day stays NULL because
        nothing precedes it in its own window. Asserted so the boundary is a
        gate rather than a docstring: a change that hoisted the fill above the
        window would pull March's average toward February's values.
        """
        rows = [
            (date(2026, 2, 12), 0.0, 500.0),   # last February day, a real value
            (date(2026, 3, 1), 0.0, None),     # leading NULL — nothing to carry
            (date(2026, 3, 2), 0.0, 60.0),
        ]
        async with _seeded_schema(rows) as engine:
            response, _ = await _evaluate_production_kpi(
                engine, anchor=_TARGET_LEG_ANCHOR,
                carry_forward=True, **self._KPI,
            )

        # March buckets are NULL then 60. The leading NULL stays NULL, so the
        # average is 60 — not (500 + 60) / 2 = 280, which is what a fill able
        # to see February would produce.
        assert response.value == pytest.approx(60.0), (
            f"the fill reached outside its own period window: {response.value}"
        )
        assert response.target == pytest.approx(500.0)


class TestPreviewSparklineReducesEachPeriod:
    """Bug-9479: the ad-hoc preview sparkline of a semi-additive KPI shows each
    month's closing balance, computed by the KPI's own reduction."""

    _ROWS = [
        (date(2026, 1, 1), 0.0, 10.0),
        (date(2026, 1, 31), 0.0, 20.0),    # January closes at 20 (rows sum 30)
        (date(2026, 2, 1), 0.0, 50.0),
        (date(2026, 2, 28), 0.0, 30.0),    # February closes at 30 (rows sum 80)
        (date(2026, 3, 1), 0.0, 100.0),
        (date(2026, 3, 2), 0.0, 120.0),
        (date(2026, 3, 3), 0.0, 90.0),     # March closes at 90 (rows sum 310)
    ]

    @pytest.mark.asyncio
    async def test_points_are_the_monthly_closing_balances(self):
        from src.api import kpis as kpis_mod

        async with _seeded_schema(self._ROWS) as engine:
            async def run_sql(model_id, sql, bearer, **kw):
                async with engine.connect() as conn:
                    result = await conn.execute(text(sql))
                    return {"rows": [dict(r._mapping) for r in result]}

            with patch.object(kpis_mod, "_execute_via_router", run_sql):
                series = await kpis_mod._build_adhoc_trend_series(
                    'measure("balance")', model_id="m1", model_slug=_SLUG,
                    bearer="t", measure_map={}, ctx=SimpleNamespace(calc_agg_mode="automatic"),
                    time_column=_TIME_COL, trend_period="month",
                    filter_where_clause=None, n_periods=3,
                    at_grain="day", non_additive_agg="last",
                )

        assert [p.value for p in series] == [20.0, 30.0, 90.0]
        assert [p.value for p in series] != [30.0, 80.0, 310.0]


    @pytest.mark.asyncio
    @pytest.mark.parametrize("end, expected", [("2026-02-01", [15.0, 20.0]), ("2026-01-15", [10.0, 15.0])])
    async def test_temporal_window_excludes_newer_rows_and_clips_the_last_period(self, end, expected):
        """F1: January's trend must never end with March's closing balance."""
        from src.api import kpis as kpis_mod
        from src.kpi_compiler import CompilerContext, compile_expression

        rows = self._ROWS + [(date(2026, 1, 10), 0.0, 15.0)]
        window = f"\"{_TIME_COL}\" >= DATE '2026-01-01' AND \"{_TIME_COL}\" < DATE '{end}'"
        async with _seeded_schema(rows) as engine:
            async def run_sql(model_id, sql, bearer, **kw):
                async with engine.connect() as conn:
                    result = await conn.execute(text(sql))
                    return {"rows": [dict(r._mapping) for r in result]}

            scalar = compile_expression('measure("balance")', CompilerContext(
                model_slug=_SLUG, calc_agg_mode="semi_additive", time_column=_TIME_COL,
                at_grain="day", non_additive_agg="last", filter_where_clause=window,
            ))
            headline = (await run_sql(None, scalar.sql, None))["rows"][0]["value"]
            with patch.object(kpis_mod, "_execute_via_router", run_sql):
                series = await kpis_mod._build_adhoc_trend_series(
                    'measure("balance")', "m1", _SLUG, "t", {},
                    SimpleNamespace(calc_agg_mode="semi_additive"),
                    time_column=_TIME_COL, trend_period="day", filter_where_clause=None,
                    time_where_clause=window, n_periods=2,
                    at_grain="day", non_additive_agg="last",
                )
        assert [p.value for p in series] == expected
        assert series[-1].value == float(headline)
        assert all(p.period.startswith("2026-01") for p in series)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["9007199254740993", "0.12345678901234567890123456789012345678", "9" * 310])
async def test_exact_source_numbers_and_literals_reach_evaluation_response(monkeypatch, raw):
    from decimal import Decimal
    from shared.schemas.pydantic_models import KPIEvaluateResponse
    from src.api import kpis
    from src.kpi_evaluator import EvaluationContext
    from src.kpi_compiler import CompilerContext, compile_expression

    expected = Decimal(raw)
    async with _seeded_schema([(_ANCHOR, expected, Decimal(1))]) as engine:
        async def router(model_id, sql, bearer, **kwargs):
            async with engine.connect() as conn:
                rows = (await conn.execute(text(sql))).mappings().all()
            return {"rows": [dict(row) for row in rows]}
        monkeypatch.setattr(kpis, "_execute_via_router", router)
        ctx = EvaluationContext(kpi_id=uuid.uuid4(), kpi_name="Exact")
        value = await kpis._evaluate_expression_via_sql('measure("base_amount")', uuid.uuid4(), _SLUG, "test", {}, ctx)
        assert value == expected
        assert KPIEvaluateResponse(value=value).model_dump(mode="json")["value_str"] == raw
        compiled = compile_expression(f"literal({raw})", CompilerContext(model_slug=_SLUG))
        async with engine.connect() as conn:
            literal = (await conn.execute(text(compiled.sql))).scalar()
        assert Decimal(str(literal)) == expected


@pytest.mark.asyncio
async def test_moving_average_value_does_not_depend_on_trend_display_period(monkeypatch):
    from src.api import kpis
    from src.kpi_evaluator import EvaluationContext
    async with _seeded_schema() as engine:
        async def router(model_id, sql, bearer, **kwargs):
            async with engine.connect() as conn:
                rows = (await conn.execute(text(_pin_today(sql)))).mappings().all()
            return {"rows": [dict(row) for row in rows]}
        monkeypatch.setattr(kpis, "_execute_via_router", router)
        values = []
        for display_period in ["month", "quarter", "year"]:
            ctx = EvaluationContext(kpi_id=uuid.uuid4(), kpi_name="Monthly", trend_period=display_period)
            values.append(await kpis._evaluate_expression_via_sql(
                'moving_avg(measure("base_amount"), "month", literal(3))', uuid.uuid4(), _SLUG,
                "test", {}, ctx, time_column=_TIME_COL))
        assert values[0] is not None
        assert values == [values[0]] * 3


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_exact_scalar_beyond_float_range_survives_cache_and_latest_persistence(tenant_schema_pool):
    """Bug-12691/F4: a real Numeric column must retain the scalar after float overflow."""
    from decimal import Decimal
    from unittest.mock import AsyncMock
    from sqlalchemy import select
    from shared.db.models import KPI, KPILatest
    from shared.schemas.pydantic_models import KPIEvaluateResponse
    from src.api.kpis import _result_to_response
    from src.api.kpi_latest import _upsert_kpi_latest_batch
    from src.kpi_cache import KpiEvalCache
    from src.kpi_evaluator import EvaluationContext, MeasureValueProvider, evaluate_kpi
    from .test_versioning_consistency_db import _isolated_schema, _seed_model

    raw = "9" * 310
    expected = Decimal(raw)
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async with factory() as session:
            model_id = await _seed_model(session)
            kpi = KPI(id=uuid.uuid4(), model_id=model_id, name="Exact",
                      expression='measure("M")', certification_status="certified")
            session.add(kpi)
            await session.commit()
            result = await evaluate_kpi(
                EvaluationContext(kpi_id=kpi.id, kpi_name=kpi.name, expression=kpi.expression),
                MeasureValueProvider(get_measure_value=AsyncMock(return_value=expected)))
            response = _result_to_response(result)
            assert response.value == expected
            assert response.value_str == raw
            cache = KpiEvalCache()
            cache.put("tenant", model_id, kpi.id, response)
            wire = cache.get("tenant", model_id, kpi.id).model_dump_json()
            restored = KPIEvaluateResponse.model_validate_json(wire)
            assert restored.value == expected and restored.value_str == raw
            outcome = await _upsert_kpi_latest_batch(session, model_id, {kpi.id: kpi}, {kpi.id: restored})
            assert outcome.persisted == 1 and outcome.failed == 0
            persisted = (await session.execute(select(KPILatest.value).where(KPILatest.kpi_id == kpi.id))).scalar_one()
            assert persisted == expected


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="requires PostgreSQL")
async def test_viewer_kpi_catalogue_matches_exact_governed_period_results(
    client, override_auth, monkeypatch, tenant_schema_pool,
):
    """The catalogue matches exact Value and Goal (Bug-16886, Bug-16900, Bug-16912)."""
    from uuid import UUID

    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import KPI, Dimension, Measure, Model, ModelVersion, UserAccessBinding
    from shared.model_snapshot.serialiser import snapshot_model
    from src.api import kpis
    from src.auth import rbac
    from .test_versioning_consistency_db import _isolated_schema, _seed_model

    money = Decimal("900719925474099.1234")
    bigint = Decimal("9007199254740993")
    may_money = Decimal("-900719925474099.2345")
    dependencies = {
        "Whole input": f'measure("balance") + {bigint}',
        "Whole bridge": 'kpi("Whole input")',
        "Money input": 'measure("base_amount")',
        "Fractional input": 'safe_ratio(kpi("Whole bridge") - kpi("Whole bridge") + 1, 8)',
    }
    prior_whole = 'prior_period(measure("balance"), "month")'
    prior_money = 'prior_period(measure("base_amount"), "month")'
    whole_fallback = f'coalesce({prior_whole}, kpi("Whole bridge"))'
    money_fallback = f'coalesce({prior_money}, kpi("Money input"))'
    fractional = Decimal(".125")
    rows = [
        (date(2026, 4, 1), money, bigint),
        (date(2026, 4, 2), Decimal(".0002"), 1),
        (date(2026, 5, 1), may_money, 10),
    ]
    cases = [
        ("Aggregate first", "aggregate_first", None, 'prior_period(measure("base_amount"), "month")',
         'prior_period(measure("balance"), "month")', "currency", "bigint", money + Decimal(".0002"), bigint + 1),
        ("Opening", "automatic", "first", 'prior_period(measure("base_amount"), "month")',
         'prior_period(measure("balance"), "month")', "currency", "bigint", money, bigint),
        ("Closing", "automatic", "last", 'prior_period(measure("balance"), "month")',
         'prior_period(measure("base_amount"), "month")', "bigint", "currency", Decimal(1), Decimal(".0002")),
        ("Minimum", "automatic", "min", 'prior_period(measure("base_amount"), "month")',
         'prior_period(measure("balance"), "month")', "currency", "bigint", Decimal(".0002"), Decimal(1)),
        ("Maximum", "automatic", "max", 'prior_period(measure("balance"), "month")',
         'prior_period(measure("base_amount"), "month")', "bigint", "currency", bigint, money),
        ("Sum", "automatic", "sum", 'prior_period(measure("base_amount"), "month")',
         'prior_period(measure("balance"), "month")', "currency", "bigint", money + Decimal(".0002"), bigint + 1),
        ("Average", "automatic", "avg", 'prior_period(measure("balance"), "month")',
         'prior_period(measure("base_amount"), "month")', "number", "number",
         (bigint + 1) / 2, (money + Decimal(".0002")) / 2),
        ("Previous closing", "automatic", "last", 'measure("base_amount")', None,
         "currency", "currency", may_money, Decimal(".0002")),
        ("Previous month-to-date opening", "automatic", "first",
         'period_to_date(measure("balance"), "month")', None,
         "bigint", "bigint", Decimal(10), bigint),
        ("Fractional goal", "automatic", "max", 'prior_period(measure("balance"), "month")',
         'prior_period(avg(measure("balance")), "month")', "bigint", "number", bigint, bigint),
        ("Whole expressions", "automatic", "first",
         'prior_period(coalesce(measure("balance"), 0), "month")',
         'prior_period(if_then_else(1, measure("balance") * 3, 0), "month")',
         "bigint", "bigint", bigint, bigint * 3),
        ("Money expressions", "aggregate_first", None,
         'prior_period(if_then_else(0.5, coalesce(measure("base_amount"), 0) + 0, 0), "month")',
         'prior_period(max_of(0, 1 * measure("base_amount")), "month")',
         "currency", "currency", money + Decimal(".0002"), money + Decimal(".0002")),
        ("Rounded and fractional expressions", "row_first", "last",
         'prior_period(round(measure("base_amount"), 4) * 1, "month")',
         'prior_period(if_then_else(1, safe_ratio(measure("balance"), 8), 0), "month")',
         "currency", "number", Decimal(".0002"), Decimal(".125")),
        ("Fractional money product", "row_first", "last",
         'prior_period(measure("base_amount") * measure("base_amount"), "month")',
         'prior_period(coalesce(measure("base_amount"), 0.00001), "month")',
         "number", "number", Decimal(".00000004"), Decimal(".0002")),
    ]
    sliced_expectations = {
        "Nested whole value": (bigint, money),
        "Nested money value": (money, bigint * 3),
        "Nested fractional value": (Decimal(".125"), money),
        "Nested whole goal": (money, bigint),
        "Referenced whole value": (bigint, money),
        "Referenced money value": (money, bigint),
        "Referenced fractional value": (fractional, money),
    }
    cases += [
        ("Nested whole value", "automatic", None,
         'coalesce(prior_period(measure("balance"), "month"), 0)',
         'coalesce(prior_period(measure("base_amount"), "month"), 0)',
         "bigint", "currency", bigint + 1, money + Decimal(".0002")),
        ("Nested money value", "automatic", None,
         'abs(-coalesce(prior_period(measure("base_amount"), "month"), 0))',
         'if_then_else(0.5, max_of(0, 3 * prior_period(measure("balance"), "month")), 0)',
         "currency", "bigint", money + Decimal(".0002"), (bigint + 1) * 3),
        ("Nested fractional value", "automatic", None,
         'coalesce(safe_ratio(prior_period(measure("balance"), "month") - 9007199254740992, 8), 0)',
         'prior_period(trailing_sum(measure("base_amount"), "month", 2), "month")',
         "number", "currency", Decimal(".25"), money + Decimal(".0002")),
        ("Nested whole goal", "automatic", None,
         'prior_period(coalesce(measure("base_amount"), 0), "month")',
         'coalesce(prior_period(measure("balance"), "month"), 0)',
         "currency", "bigint", money + Decimal(".0002"), bigint + 1),
        ("Referenced whole value", "automatic", None, whole_fallback, money_fallback,
         "bigint", "currency", bigint + 1, money + Decimal(".0002")),
        ("Referenced money value", "automatic", None, f'abs(-{money_fallback})', whole_fallback,
         "currency", "bigint", money + Decimal(".0002"), bigint + 1),
        ("Referenced fractional value", "automatic", None,
         f'coalesce(kpi("Fractional input"), {prior_whole})', money_fallback,
         "number", "currency", fractional, money + Decimal(".0002")),
    ]

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _), _seeded_schema(rows) as source:
        async with factory() as db:
            model_id = await _seed_model(db)
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            model.slug = _SLUG
            project_id = model.project_id
            date_dimension = Dimension(id=uuid.uuid4(), model_id=model_id, name=_TIME_COL, is_time_dim=True)
            db.add_all([
                date_dimension,
                Measure(model_id=model_id, name="base_amount", data_type="money"),
                Measure(model_id=model_id, name="balance", data_type="bigint"),
                UserAccessBinding(project_id=project_id, user_identity=override_auth.user_id,
                                  role="viewer", source="manual"),
            ])
            ids = {}
            for name, mode, reduction, expression, goal, *_expected in cases:
                kpi = KPI(
                    id=uuid.uuid4(), model_id=model_id, name=name, is_deployed=True,
                    expression=expression, target_type="expression" if goal else "prior_period",
                    target_expression=goal, target_period="month", time_dimension_id=date_dimension.id,
                    calc_agg_mode=mode, non_additive_agg=reduction,
                    at_grain="day" if reduction else None, status_expression="custom status formula",
                    business_definition={"_compiled": {"expression": expression}}
                    if name in ("Previous closing", "Nested money value") else None,
                )
                ids[name] = str(kpi.id)
                db.add(kpi)
            for name, expression in dependencies.items():
                kpi = KPI(id=uuid.uuid4(), model_id=model_id, name=name, expression=expression, is_deployed=True)
                ids[name] = str(kpi.id)
                db.add(kpi)
            await db.flush()
            version = ModelVersion(model_id=model_id, version_number=1, created_by="test",
                                   snapshot_json=await snapshot_model(model_id, db))
            db.add(version)
            await db.flush()
            model.deployed_version_id = version.id
            # A draft edit after publication must not affect either type or evaluation.
            draft = await db.get(KPI, UUID(ids["Opening"]))
            draft.expression = 'avg(measure("base_amount"))'
            for name in ("Whole input", "Money input"):
                draft = await db.get(KPI, UUID(ids[name]))
                draft.expression = 'avg(measure("base_amount"))'
            await db.commit()

        async def tenant_db(*_args):
            async with factory() as db:
                yield db

        execute = kpis._execute_via_router

        async def execute_source(_model_id, sql, _bearer, **_kwargs):
            if kpis._kpi_dry_run_sql.get() is not None:
                return await execute(_model_id, sql, _bearer, **_kwargs)
            async with source.connect() as connection:
                result = (await connection.execute(text(_pin_today(sql)))).mappings().all()
            return {"rows": [dict(row) for row in result]}

        async def prove_bound(*, statements, **_kwargs):
            async with source.connect() as connection:
                for statement in statements:
                    await connection.execute(text("EXPLAIN " + _pin_today(statement)))
            return [True] * len(statements)

        async def prove_one(*, sql, **kwargs):
            return (await prove_bound(statements=[sql], **kwargs))[0]

        monkeypatch.setattr(kpis, "get_tenant_db", tenant_db)
        monkeypatch.setattr(rbac, "get_tenant_db", tenant_db)
        monkeypatch.setattr(kpis, "probe_binds", prove_one)
        monkeypatch.setattr(kpis, "_execute_via_router", execute_source)
        monkeypatch.setattr(kpis, "probe_binds_batch", prove_bound)
        prefix = f"/api/v1/projects/{project_id}/models/{model_id}/kpis"
        catalogue_response = await client.get(prefix, params={"deployed_only": "true"})
        assert catalogue_response.status_code == 200, catalogue_response.text
        catalogue = {row["name"]: row for row in catalogue_response.json()}
        assert catalogue.keys() == ids.keys()
        async def evaluate_slice(names, operator, date_value):
            response = await client.post(f"{prefix}/evaluate-batch", json={
                "kpi_ids": [ids[name] for name in names],
                "filters": [{"dimension_id": str(date_dimension.id), "operator": operator, "value": date_value}],
            })
            assert response.status_code == 200, response.text
            return {result["kpi_id"]: result for result in response.json()["results"]}

        batch = await evaluate_slice(ids.keys() - sliced_expectations.keys() - dependencies.keys(), "gte", "2026-04-01")
        batch.update(await evaluate_slice(sliced_expectations, "eq", "2026-04-01"))
        for name, _, _, _, _, value_type, goal_type, value, goal in cases:
            row = catalogue[name]
            assert row["expression"] is row["target_expression"] is row["business_definition"] is None
            assert row["status_expression"] is None
            native = row["native_metadata"]
            assert native["value_governed"] and native["goal_governed"]
            assert native["status_kind"] == "unsupported"
            assert (native["value_data_type"], native["goal_data_type"]) == (value_type, goal_type)
            response = await client.post(f"{prefix}/{ids[name]}/evaluate")
            assert response.status_code == 200, response.text
            sliced_value, sliced_goal = sliced_expectations.get(name, (value, goal))
            for result, expected_value, expected_goal in (
                (response.json(), value, goal), (batch[ids[name]], sliced_value, sliced_goal),
            ):
                assert Decimal(str(result["value"])) == expected_value, (name, result)
                assert Decimal(str(result["target"])) == expected_goal, (name, result)
        blank_period, = (await evaluate_slice(["Nested whole value"], "eq", "2026-05-01")).values()
        assert Decimal(str(blank_period["value"])) == Decimal(str(blank_period["target"])) == 0
        empty_prior = await evaluate_slice(
            ["Referenced whole value", "Referenced money value", "Referenced fractional value"], "eq", "2026-05-01",
        )
        for name, expected_value, expected_goal in (
            ("Referenced whole value", bigint + 10, may_money),
            ("Referenced money value", abs(may_money), bigint + 10),
            ("Referenced fractional value", fractional, may_money),
        ):
            result = empty_prior[ids[name]]
            assert Decimal(str(result["value"])) == expected_value, (name, result)
            assert Decimal(str(result["target"])) == expected_goal, (name, result)

        for name in ("Opening", "Referenced whole value", "Referenced money value"):
            detail = await client.get(f"{prefix}/{ids[name]}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["native_metadata"] == catalogue[name]["native_metadata"]
