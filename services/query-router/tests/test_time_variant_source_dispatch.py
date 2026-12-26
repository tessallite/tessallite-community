"""
Time-variant measures on the source route.

Coverage:
  - rewrite_for_source: a ytd variant dispatches to the variant emitter
  - rewrite_for_source: a prior_year variant dispatches to the variant emitter
  - semi-additive bases, count-distinct cumulation, unmocked YTD emission

These began as tests of the router's DAX time-variant hints; DAX is now
planned in the gateway (Bug-10554), the hints are gone (Bug-12446), and the
same behaviour is asserted on stored variant measures.
"""
from __future__ import annotations

import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from conftest import attach_fixture_deployed_shape
from period_test_hierarchy import adapt_extracts, public_outputs, register_extract, settled

from src.ir.logical_query import LogicalQuery, BoundQuery
from src.rewrite.period_operations import MIXED_MEMBERS_PREFIX as _PERIOD_FLAG
from label_ids import label_id

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SUMMARIZE_SQL = 'SELECT "Year", "Revenue" FROM testmodel GROUP BY "Year"'


def _make_variant_bound_query(
    measure_name: str = "Revenue",
    dim_name: str = "Year",
    variant_kind: str | None = None,
) -> BoundQuery:
    """Build a minimal BoundQuery whose measure is optionally a time variant."""
    model = types.SimpleNamespace(
        id=label_id("m-1"),
        slug="testmodel",
        display_name="Test Model",
        deployed_version_id="v1",
    )
    m = types.SimpleNamespace(
        id="meas-1",
        name=measure_name,
        default_agg="sum",
        is_additive=True,
        measure_type="standard",
        expression=None,
        calc_agg_mode=None,
        semi_additive_behavior=None,
        variant_kind=variant_kind,
        variant_n=None,
        source_column_id=label_id("col-1"),
        user_defined_attribute_id=None,
        calendar_model_table_id=None,
        # A time comparison works from the measure's default date dimension:
        # the date column the time field below is built on.
        variant_of_measure_id=None,
        date_dimension_column_id=label_id("col-2"),
        date_dimension_uda_id=None,
    )
    d = types.SimpleNamespace(
        id=label_id("dim-1"),
        name=dim_name,
        source_column_id=label_id("col-2"),
        user_defined_attribute_id=None,
        calc_expression=None,
        dimension_kind="time",
        is_time_dim=True,
        time_grain="year",
    )
    lq = LogicalQuery(
        model_id=label_id("m-1"),
        protocol="jdbc",
        raw_query=_SUMMARIZE_SQL,
        requested_measures=[measure_name],
        requested_dimensions=[dim_name],
        filters=[],
        grain=[dim_name],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="abc123",
    )
    return BoundQuery(
        logical_query=lq,
        model=model,
        resolved_measures=[m],
        resolved_dimensions=[d],
        resolved_filters=[],
    )


def _make_derived_time_bound_query(
    *,
    derived_name: str,
    derived_expr: str,
    time_grain: str,
    variant_kind: str,
) -> BoundQuery:
    model = types.SimpleNamespace(
        id=label_id("m-1"),
        slug="testmodel",
        display_name="Test Model",
        deployed_version_id="v1",
    )
    measure = types.SimpleNamespace(
        id="meas-1",
        name=f"Revenue {variant_kind}",
        default_agg="sum",
        is_additive=True,
        measure_type="standard",
        expression=None,
        calc_agg_mode=None,
        semi_additive_behavior=None,
        variant_kind=variant_kind,
        variant_n=None,
        source_column_id=label_id("col-revenue"),
        user_defined_attribute_id=None,
        calendar_model_table_id=None,
        # The variant's date is its default date dimension (the sale date) and
        # its periods are the levels of the calendar hierarchy built on it.
        variant_of_measure_id=None,
        date_dimension_column_id=label_id("col-business-date"),
        date_dimension_uda_id=None,
        hierarchy_id=label_id("hier-calendar"),
    )
    # Bug-11016: the period fields are the levels of the calendar hierarchy
    # built on the sale date: year, quarter and month written as formulas of
    # the date, and the date itself as the finest level.
    levels = {
        f"business_date_{part}": types.SimpleNamespace(
            id=label_id(f"dim-business_date_{part}"),
            name=f"business_date_{part}",
            source_column_id=None,
            user_defined_attribute_id=label_id(f"uda-business_date_{part}"),
            calc_expression=None,
            dimension_kind="time",
            is_time_dim=True,
            time_grain=part,
            hierarchy_id=label_id("hier-calendar"),
        )
        for part in _CALENDAR_PARTS
    }
    base_date_dim = types.SimpleNamespace(
        id=label_id("dim-business-date"),
        name="business_date",
        source_column_id=label_id("col-business-date"),
        user_defined_attribute_id=None,
        calc_expression=None,
        dimension_kind="time",
        is_time_dim=True,
        time_grain="day",
        hierarchy_id=label_id("hier-calendar"),
    )
    if derived_expr == "sale_date":
        derived_dim = base_date_dim
    elif derived_name in levels:
        derived_dim = levels[derived_name]
    else:
        # A level the test writes itself replaces the standard level of the
        # same unit; its formula is served by the database double.
        _EXTRA_UDAS[derived_name] = derived_expr
        levels.pop(f"business_date_{time_grain}", None)
        derived_dim = types.SimpleNamespace(
            **{**vars(next(iter(levels.values()))), "id": label_id(f"dim-{derived_name}"),
               "name": derived_name, "user_defined_attribute_id": label_id(f"uda-{derived_name}"),
               "time_grain": time_grain},
        )
    lq = LogicalQuery(
        model_id=label_id("m-1"),
        protocol="jdbc",
        raw_query=(
            f'SELECT {derived_name}, "{measure.name}" '
            f"FROM testmodel GROUP BY {derived_name}"
        ),
        requested_measures=[measure.name],
        requested_dimensions=[derived_name],
        filters=[],
        grain=[derived_name],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="derived-time",
    )
    return BoundQuery(
        logical_query=lq,
        model=model,
        resolved_measures=[measure],
        resolved_dimensions=[derived_dim],
        resolved_filters=[],
        resolved_dimensions_by_name={
            **levels,
            derived_dim.name: derived_dim,
            base_date_dim.name: base_date_dim,
        },
    )


_CALENDAR_PARTS = {
    "year": "EXTRACT(YEAR FROM sale_date)",
    "quarter": "EXTRACT(QUARTER FROM sale_date)",
    "month": "EXTRACT(MONTH FROM sale_date)",
}


_EXTRA_UDAS: dict[str, str] = {}


def _calendar_udas(table_id=label_id("tbl-sales")):
    return [
        types.SimpleNamespace(
            id=label_id(f"uda-{name}"), model_id=label_id("m-1"), table_id=table_id, name=name,
            expression=expression, output_data_type="integer",
            validated=True, validation_error=None,
        )
        for name, expression in _EXTRA_UDAS.items()
    ] + [
        types.SimpleNamespace(
            id=label_id(f"uda-business_date_{part}"), model_id=label_id("m-1"), table_id=table_id,
            name=f"business_date_{part}", expression=expression,
            output_data_type="integer", validated=True, validation_error=None,
        )
        for part, expression in _CALENDAR_PARTS.items()
    ]


# A hierarchy that supplies a figure's periods declares the figure's date (the
# sale date) as its period date.
_ON_SALE_DATE = {"date_config": {
    "source_attribute_id": label_id("col-business-date"),
    "source_attribute_source": "physical_column",
}}


def _derived_time_db(*, include_birth_date: bool = False) -> AsyncMock:
    revenue_col = types.SimpleNamespace(
        id=label_id("col-revenue"),
        column_name="revenue_amount",
        model_table_id=label_id("tbl-sales"),
    )
    date_col = types.SimpleNamespace(
        id=label_id("col-business-date"),
        column_name="sale_date",
        model_table_id=label_id("tbl-sales"),
        data_type="date",
    )
    birth_col = types.SimpleNamespace(
        id=label_id("col-birth-year"), column_name="birth_year",
        model_table_id=label_id("tbl-sales"), data_type="integer",
    )
    table = types.SimpleNamespace(
        id=label_id("tbl-sales"),
        physical_name="demo.sales",
        alias="base",
        table_type="fact",
        source_id=label_id("src-1"),
    )
    join_res = MagicMock()
    join_res.scalars.return_value.all.return_value = []

    async def _db_execute(stmt):
        text = str(stmt)
        if "hierarchy_definitions" in text.lower():
            r = MagicMock()
            r.first.return_value = ("standard", None)
            r.all.return_value = [("standard", None)]
            return r
        if "user_defined_attribute" in text.lower():
            r = MagicMock()
            r.scalars.return_value.all.return_value = _calendar_udas()
            return r
        if "ModelColumn" in text or "model_column" in text.lower():
            r = MagicMock()
            r.scalars.return_value.all.return_value = (
                [revenue_col, date_col, birth_col] if include_birth_date
                else [revenue_col, date_col]
            )
            return r
        if "ModelTable" in text or "model_table" in text.lower():
            r = MagicMock()
            r.scalars.return_value.all.return_value = [table]
            return r
        if "Join" in text or "join" in text.lower():
            return join_res
        r = MagicMock()
        r.scalars.return_value.all.return_value = []
        r.scalar_one_or_none.return_value = None
        r.all.return_value = []
        r.first.return_value = None
        return r

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=_db_execute)
    db.get = AsyncMock(return_value=None)
    return db


# ---------------------------------------------------------------------------
# rewrite_for_source — variant dispatch
# ---------------------------------------------------------------------------

class TestRewriterVariantDispatch:
    """
    A stored variant measure (ytd, prior_year) reaches
    emit_variant_expression.
    """

    @pytest.mark.asyncio
    async def test_ytd_variant_dispatches_to_the_emitter(self):
        """variant_kind='ytd' → emit_variant_expression called."""
        bound = _make_variant_bound_query(
            measure_name="Revenue",
            dim_name="Year",
            variant_kind="ytd",
        )

        _col = types.SimpleNamespace(
            id=label_id("col-1"),
            column_name="revenue_amount",
            model_table_id=label_id("tbl-1"),
        )
        _time_col = types.SimpleNamespace(
            id=label_id("col-2"),
            column_name="sale_date",
            model_table_id=label_id("tbl-1"),
            # Bug-3607: the variant date anchor must resolve to a DATE/TIMESTAMP
            # column. A realistic time-dim source column is DATE-typed.
            data_type="date",
        )
        _table = types.SimpleNamespace(
            id=label_id("tbl-1"),
            physical_name="demo.sales",
            alias="base",
            table_type="fact",
            source_id=label_id("src-1"),
        )
        _join_res = MagicMock()
        _join_res.scalars.return_value.all.return_value = []

        async def _db_execute(stmt):
            text = str(stmt)
            if "ModelColumn" in text or "model_column" in text.lower():
                r = MagicMock()
                r.scalars.return_value.all.return_value = [_col, _time_col]
                return r
            if "ModelTable" in text or "model_table" in text.lower():
                r = MagicMock()
                r.scalars.return_value.all.return_value = [_table]
                return r
            if "Join" in text or "join" in text.lower():
                return _join_res
            if "DataSource" in text or "data_source" in text.lower():
                r = MagicMock()
                r.scalar_one_or_none.return_value = None
                return r
            r = MagicMock()
            r.scalars.return_value.all.return_value = []
            r.scalar_one_or_none.return_value = None
            return r

        db = AsyncMock()
        db.execute = AsyncMock(side_effect=_db_execute)
        db.get = AsyncMock(return_value=None)

        if True:
            from src.rewrite.query_rewriter import rewrite_for_source
            await attach_fixture_deployed_shape(bound, db)
            sql = await rewrite_for_source(bound, db)

        # The variant is calculated as a running total inside the year.
        assert _PERIOD_FLAG in sql and "UNBOUNDED PRECEDING" in sql

    @pytest.mark.asyncio
    async def test_prior_year_variant_dispatches_to_the_emitter(self):
        """variant_kind='prior_year' → emit called."""
        bound = _make_variant_bound_query(
            measure_name="Sales",
            dim_name="Date",
            variant_kind="prior_year",
        )

        _col = types.SimpleNamespace(
            id=label_id("col-1"),
            column_name="sales_amount",
            model_table_id=label_id("tbl-1"),
        )
        _time_col = types.SimpleNamespace(
            id=label_id("col-2"),
            column_name="order_date",
            model_table_id=label_id("tbl-1"),
            # Bug-3607: variant date anchor must resolve to a DATE column.
            data_type="date",
        )
        _table = types.SimpleNamespace(
            id=label_id("tbl-1"),
            physical_name="demo.orders",
            alias="base",
            table_type="fact",
            source_id=label_id("src-1"),
        )
        _join_res = MagicMock()
        _join_res.scalars.return_value.all.return_value = []

        async def _db_execute(stmt):
            text = str(stmt)
            if "ModelColumn" in text or "model_column" in text.lower():
                r = MagicMock()
                r.scalars.return_value.all.return_value = [_col, _time_col]
                return r
            if "ModelTable" in text or "model_table" in text.lower():
                r = MagicMock()
                r.scalars.return_value.all.return_value = [_table]
                return r
            if "Join" in text or "join" in text.lower():
                return _join_res
            r = MagicMock()
            r.scalars.return_value.all.return_value = []
            r.scalar_one_or_none.return_value = None
            return r

        db = AsyncMock()
        db.execute = AsyncMock(side_effect=_db_execute)
        db.get = AsyncMock(return_value=None)

        if True:
            from src.rewrite.query_rewriter import rewrite_for_source
            await attach_fixture_deployed_shape(bound, db)
            sql = await rewrite_for_source(bound, db)

        # The variant is calculated as the counterpart in the previous year.
        assert _PERIOD_FLAG in sql and "LAG(" in sql and "UNBOUNDED PRECEDING" not in sql

    @pytest.mark.asyncio
    async def test_plain_measure_has_no_variant_dispatch(self):
        """A plain measure does not reach the variant dispatch."""
        bound = _make_variant_bound_query(
            measure_name="Revenue",
            dim_name="Year",
            variant_kind=None,
        )

        _col = types.SimpleNamespace(
            id=label_id("col-1"),
            column_name="revenue_amount",
            model_table_id=label_id("tbl-1"),
        )
        _time_col = types.SimpleNamespace(
            id=label_id("col-2"),
            column_name="sale_date",
            model_table_id=label_id("tbl-1"),
            # Bug-3607: the variant date anchor must resolve to a DATE/TIMESTAMP
            # column. A realistic time-dim source column is DATE-typed.
            data_type="date",
        )
        _table = types.SimpleNamespace(
            id=label_id("tbl-1"),
            physical_name="demo.sales",
            alias="base",
            table_type="fact",
            source_id=label_id("src-1"),
        )
        _join_res = MagicMock()
        _join_res.scalars.return_value.all.return_value = []

        async def _db_execute(stmt):
            text = str(stmt)
            if "ModelColumn" in text or "model_column" in text.lower():
                r = MagicMock()
                r.scalars.return_value.all.return_value = [_col, _time_col]
                return r
            if "ModelTable" in text or "model_table" in text.lower():
                r = MagicMock()
                r.scalars.return_value.all.return_value = [_table]
                return r
            if "Join" in text or "join" in text.lower():
                return _join_res
            r = MagicMock()
            r.scalars.return_value.all.return_value = []
            r.scalar_one_or_none.return_value = None
            return r

        db = AsyncMock()
        db.execute = AsyncMock(side_effect=_db_execute)
        db.get = AsyncMock(return_value=None)

        if True:
            from src.rewrite.query_rewriter import rewrite_for_source
            await attach_fixture_deployed_shape(bound, db)
            sql = await rewrite_for_source(bound, db)

        assert _PERIOD_FLAG not in sql and " OVER " not in sql


# ---------------------------------------------------------------------------
# Unmocked YTD — proves calendar preflight + real emission
# ---------------------------------------------------------------------------

class TestYtdUnmockedEmission:
    """A ytd variant exercises the full calendar preflight and the real
    emit_variant_expression without patches."""

    @pytest.mark.asyncio
    async def test_ytd_variant_emits_real_variant_sql(self):
        """A ytd variant with a hierarchy calendar_type='standard'
        must emit real YTD SQL through the unpatched emitter."""
        bound = _make_variant_bound_query(
            measure_name="Revenue",
            dim_name="Year",
            variant_kind="ytd",
        )

        _col = types.SimpleNamespace(
            id=label_id("col-1"),
            column_name="revenue_amount",
            model_table_id=label_id("tbl-1"),
        )
        _time_col = types.SimpleNamespace(
            id=label_id("col-2"),
            column_name="sale_date",
            model_table_id=label_id("tbl-1"),
            # Bug-3607: the variant date anchor must resolve to a DATE/TIMESTAMP
            # column. A realistic time-dim source column is DATE-typed.
            data_type="date",
        )
        _table = types.SimpleNamespace(
            id=label_id("tbl-1"),
            physical_name="demo.sales",
            alias="base",
            table_type="fact",
            source_id=label_id("src-1"),
        )
        _join_res = MagicMock()
        _join_res.scalars.return_value.all.return_value = []

        _hierarchy_id = label_id("hier-1")

        _src_col = types.SimpleNamespace(
            id=label_id("col-2"), model_table_id=label_id("tbl-1"),
        )

        async def _db_execute(stmt):
            text = str(stmt)
            if "hierarchy_definitions" in text.lower():
                r = MagicMock()
                r.first.return_value = ("standard", None)
                r.all.return_value = [("standard", None)]
                return r
            if "ModelColumn" in text or "model_column" in text.lower():
                r = MagicMock()
                r.scalars.return_value.all.return_value = [_col, _time_col]
                return r
            if "ModelTable" in text or "model_table" in text.lower():
                r = MagicMock()
                r.scalars.return_value.all.return_value = [_table]
                return r
            if "Join" in text or "join" in text.lower():
                return _join_res
            r = MagicMock()
            r.scalars.return_value.all.return_value = []
            r.scalar_one_or_none.return_value = None
            r.all.return_value = []
            r.first.return_value = None
            return r

        db = AsyncMock()
        db.execute = AsyncMock(side_effect=_db_execute)
        db.get = AsyncMock(return_value=_src_col)

        from src.rewrite.query_rewriter import rewrite_for_source
        await attach_fixture_deployed_shape(bound, db)
        sql = await rewrite_for_source(bound, db)

        assert "SUM" in sql.upper(), f"Expected SUM in emitted SQL: {sql}"
        assert "YEAR" in sql.upper() or "EXTRACT" in sql.upper(), (
            f"Expected YTD period logic in SQL: {sql}"
        )


def _variant_render_db() -> AsyncMock:
    """Minimal DB mock that lets ``rewrite_for_source`` reach the variant
    dispatch block in source_sql (fact table + revenue/date columns, a
    standard calendar). Shared by the count_distinct variant guard tests."""
    _col = types.SimpleNamespace(
        id=label_id("col-1"), column_name="revenue_amount", model_table_id=label_id("tbl-1"),
    )
    _time_col = types.SimpleNamespace(
        id=label_id("col-2"), column_name="sale_date", model_table_id=label_id("tbl-1"),
        data_type="date",
    )
    _table = types.SimpleNamespace(
        id=label_id("tbl-1"), physical_name="demo.sales", alias="base",
        table_type="fact", source_id=label_id("src-1"),
    )
    _src_col = types.SimpleNamespace(id=label_id("col-2"), model_table_id=label_id("tbl-1"))

    async def _db_execute(stmt):
        text = str(stmt)
        if "hierarchy_definitions" in text.lower():
            r = MagicMock()
            r.first.return_value = ("standard", None)
            r.all.return_value = [("standard", None)]
            return r
        if "ModelColumn" in text or "model_column" in text.lower():
            r = MagicMock()
            r.scalars.return_value.all.return_value = [_col, _time_col]
            return r
        if "ModelTable" in text or "model_table" in text.lower():
            r = MagicMock()
            r.scalars.return_value.all.return_value = [_table]
            return r
        r = MagicMock()
        r.scalars.return_value.all.return_value = []
        r.scalar_one_or_none.return_value = None
        r.all.return_value = []
        r.first.return_value = None
        return r

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=_db_execute)
    db.get = AsyncMock(return_value=_src_col)
    return db


class TestCountDistinctCumulationGuard:
    """Bug-6229: count_distinct is non-additive, so cumulation/moving-window
    variants (which SUM the per-period distinct counts) must fail loud rather
    than emit an inflated running total. Lag/parallel-period variants stay
    allowed. Exercises the real guard in source_sql (not a constant check)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("variant", ["ytd", "qtd", "mtd", "trailing_n", "moving_avg_n"])
    async def test_count_distinct_cumulation_preserves_membership_or_moving_guard(self, variant):
        import sqlite3
        import sqlglot
        from src.ir.logical_query import SemanticBindingError
        from src.rewrite.query_rewriter import rewrite_for_source

        bound = _make_derived_time_bound_query(
            derived_name="business_date", derived_expr="sale_date",
            time_grain="day", variant_kind=variant,
        )
        bound.resolved_dimensions = [bound.resolved_dimensions_by_name["business_date"]]
        bound.resolved_measures[0].default_agg = "count_distinct"
        db = _derived_time_db()

        await attach_fixture_deployed_shape(bound, db)
        if variant in {"trailing_n","moving_avg_n"}:
            with pytest.raises(SemanticBindingError) as exc:
                await rewrite_for_source(bound, db)
            assert "count_distinct" in str(exc.value).lower() or "distinct count" in str(exc.value).lower()
            return
        tree = adapt_extracts(sqlglot.parse_one(await rewrite_for_source(bound, db), read="postgres"))
        with sqlite3.connect(":memory:") as conn:
            register_extract(conn)
            conn.execute("ATTACH DATABASE ':memory:' AS demo")
            conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount TEXT)")
            conn.executemany("INSERT INTO demo.sales VALUES (?,?)",[("2026-01-01","A"),("2026-01-01","B"),("2026-01-02","B"),("2026-01-02","C"),("2026-01-02",None)])
            assert settled(conn.execute(tree.sql(dialect="sqlite")))[1] == [("2026-01-01",2),("2026-01-02",3)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("variant", ["prior_year", "prior_quarter", "lag"])
    async def test_count_distinct_parallel_period_variant_allowed(self, variant):
        """A prior-period / lag variant references ONE period's distinct count,
        which is correct — it must NOT be rejected by the cumulation guard."""
        from src.rewrite.query_rewriter import rewrite_for_source

        bound = _make_derived_time_bound_query(
            derived_name="business_date", derived_expr="sale_date",
            time_grain="day", variant_kind=variant,
        )
        bound.resolved_dimensions = [bound.resolved_dimensions_by_name["business_date"]]
        bound.resolved_measures[0].default_agg = "count_distinct"

        # Must not raise the count_distinct cumulation guard; emits SQL.
        await attach_fixture_deployed_shape(bound, _derived_time_db())
        sql = await rewrite_for_source(bound, _derived_time_db())
        assert "COUNT(DISTINCT" in sql.upper()


class TestSemiAdditiveVariantBase:
    """Bug-6571: a semi-additive measure (balance) with an admissible
    lag/parallel_period variant must wrap the SEMI-ADDITIVE base aggregation
    (last_non_empty/first_non_empty/min/max/avg_of_children), NOT SUM.

    Emitting LAG(SUM(balance)) sums every intra-period balance row before the
    window compares periods, so the prior-period value is a nonsense grand
    total instead of the period-end balance -> wrong numbers reach the BI
    client. The fix wraps LAG(last_non_empty(balance)).
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("variant", ["prior_year", "lag"])
    async def test_semi_additive_variant_wraps_last_non_empty(self, variant):
        from src.rewrite.query_rewriter import rewrite_for_source

        bound = _make_variant_bound_query(
            measure_name="Account Balance",
            dim_name="Year",
            variant_kind=variant,
        )
        bound.resolved_measures[0].semi_additive_behavior = "last_non_empty"
        bound.resolved_measures[0].default_agg = "last_non_empty"

        await attach_fixture_deployed_shape(bound, _variant_render_db())
        sql = await rewrite_for_source(bound, _variant_render_db())
        upper = sql.upper()
        # Bug-10610: the period-end balance is the total of the members on the
        # last non-empty date of the period: an inner window finds that date,
        # the outer aggregate totals the values on it.
        assert "MAX(CASE WHEN NOT \"BASE\".\"REVENUE_AMOUNT\" IS NULL" in upper, (
            f"Expected last_non_empty date pick, got: {sql}"
        )
        # Bug-11016: the closing total is the cell's value; the comparison
        # reads the neighbouring cell outside the persona model query.
        assert "SUM(CASE WHEN" in upper and 'LAG("TESS_CELLS".' in upper, (
            f"Expected closing total, got: {sql}"
        )
        # The plain SUM(balance) over every row must NOT be the window's base.
        assert "SUM(\"BASE\".\"REVENUE_AMOUNT\")" not in upper, (
            f"Semi-additive variant must not sum the balance column: {sql}"
        )

    @pytest.mark.asyncio
    async def test_first_non_empty_variant_wraps_array_agg_asc(self):
        from src.rewrite.query_rewriter import rewrite_for_source

        bound = _make_variant_bound_query(
            measure_name="Account Balance",
            dim_name="Year",
            variant_kind="prior_year",
        )
        bound.resolved_measures[0].semi_additive_behavior = "first_non_empty"
        bound.resolved_measures[0].default_agg = "first_non_empty"

        await attach_fixture_deployed_shape(bound, _variant_render_db())
        sql = await rewrite_for_source(bound, _variant_render_db())
        upper = sql.upper()
        assert "MIN(CASE WHEN NOT \"BASE\".\"REVENUE_AMOUNT\" IS NULL" in upper, (
            f"Expected first_non_empty date pick, got: {sql}"
        )
        assert "SUM(\"BASE\".\"REVENUE_AMOUNT\")" not in upper

    @pytest.mark.asyncio
    async def test_min_semi_additive_variant_wraps_min_not_sum(self):
        from src.rewrite.query_rewriter import rewrite_for_source

        bound = _make_variant_bound_query(
            measure_name="Account Balance",
            dim_name="Year",
            variant_kind="prior_year",
        )
        bound.resolved_measures[0].semi_additive_behavior = "min"
        bound.resolved_measures[0].default_agg = "min"

        await attach_fixture_deployed_shape(bound, _variant_render_db())
        sql = await rewrite_for_source(bound, _variant_render_db())
        upper = sql.upper()
        # Bug-10610: MIN over the per-date totals, not over raw rows.
        assert "MIN(\"TESSALLITE_SA\"." in upper and 'LAG("TESS_CELLS".' in upper, (
            f"Expected MIN base for semi-additive min, got: {sql}"
        )
        assert "SUM(CASE WHEN NOT \"BASE\".\"SALE_DATE\" IS NULL THEN \"BASE\".\"REVENUE_AMOUNT\" END) OVER" in upper
        assert "LAG(SUM(" not in upper


# ---------------------------------------------------------------------------
# Derived time-grain dispatch — period variants anchor to base date column
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("projection, base_agg", [
    ('"Revenue ytd"', "avg"),
    ('AVG("Revenue ytd")', "avg"),
    ('AVG("Revenue ytd")', "sum"),
])
async def test_average_period_to_date_weights_underlying_nonnull_rows(projection, base_agg):
    """Unequal month counts make SUM(AVG(amount)) differ from cumulative AVG."""
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source

    bound = _make_derived_time_bound_query(
        derived_name="business_date_month",
        derived_expr="EXTRACT(MONTH FROM sale_date)",
        time_grain="month",
        variant_kind="ytd",
    )
    bound.resolved_measures[0].default_agg = base_agg
    bound.resolved_measures[0].is_additive = base_agg != "avg"
    sql = (
        f"SELECT business_date_month, {projection} "
        "FROM testmodel GROUP BY business_date_month"
    )
    bound.logical_query = parse_sql_to_ir(sql, str(label_id("m-1")))
    db = _derived_time_db()
    await attach_fixture_deployed_shape(bound, db)

    tree = sqlglot.parse_one(await rewrite_for_source(bound, db), read="postgres")
    adapt_extracts(tree)
    with sqlite3.connect(":memory:") as conn:
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount REAL)")
        conn.executemany("INSERT INTO demo.sales VALUES (?,?)",[("2026-01-01",100)]+[("2026-02-01",0)]*9+[("2026-02-01",None)])
        assert settled(conn.execute(tree.sql(dialect="sqlite")))[1] == [(1,100),(2,10)]


@pytest.mark.asyncio
@pytest.mark.parametrize("cohort_filter", [False, True])
@pytest.mark.parametrize("reverse_dimensions", [False, True])
async def test_parser_to_source_preserves_declared_independent_birth_year(cohort_filter,reverse_dimensions):
    """A selected birth cohort cannot be lifted as the sales figure's period."""
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source

    bound = _make_derived_time_bound_query(
        derived_name="business_date_month",
        derived_expr="EXTRACT(MONTH FROM sale_date)",
        time_grain="month",
        variant_kind="ytd",
    )
    measure = bound.resolved_measures[0]
    measure.hierarchy_id = label_id("hier-calendar")
    measure.resolved_date_col_id = label_id("col-business-date")
    birth = types.SimpleNamespace(
        id=label_id("dim-birth-year"), name="birth_year",
        source_column_id=label_id("col-birth-year"), user_defined_attribute_id=None,
        calc_expression=None, dimension_kind="time", is_time_dim=True,
        time_grain="year", hierarchy_id=label_id("hier-birth"),
    )
    bound.resolved_dimensions.append(birth)
    if reverse_dimensions:
        bound.resolved_dimensions.reverse()
    bound.resolved_dimensions_by_name[birth.name] = birth
    sql = (
        'SELECT business_date_month, birth_year, SUM("Revenue ytd") '
        'FROM testmodel ' + ('WHERE birth_year = 2000 ' if cohort_filter else '') +
        'GROUP BY business_date_month, birth_year ORDER BY business_date_month,birth_year'
    )
    bound.logical_query = parse_sql_to_ir(sql, str(label_id("m-1")))
    bound.resolved_filters = list(bound.logical_query.filters)
    assert set(bound.logical_query.grain) == {"business_date_month", "birth_year"}
    assert [(f.dimension_name, f.value) for f in bound.resolved_filters] == ([("birth_year",2000)] if cohort_filter else [])
    db = _derived_time_db(include_birth_date=True)
    await attach_fixture_deployed_shape(bound, db)

    tree = sqlglot.parse_one(await rewrite_for_source(bound,db),read="postgres")
    adapt_extracts(tree)
    with sqlite3.connect(":memory:") as conn:
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount REAL,birth_year INTEGER)")
        conn.executemany("INSERT INTO demo.sales VALUES (?,?,?)",[(f"2026-0{month}-01",amount,birth) for month in range(1,4) for amount,birth in [(100,2000),(900,2001)]])
        _columns, _rows = settled(conn.execute(tree.sql(dialect="sqlite")))
        assert _columns == ["business_date_month","birth_year","sum"]  # Bug-12993: unaliased SUM
        assert _rows == [(month,birth,month*amount) for month in range(1,4) for amount,birth in [(100,2000),(900,2001)] if not cohort_filter or birth==2000]


@pytest.mark.asyncio
@pytest.mark.parametrize("projections", [
    'SUM("Revenue ytd") AS first_value, SUM("Revenue ytd") AS second_value',
    '"Revenue ytd" AS first_value, "Revenue ytd" AS second_value',
    '"Revenue ytd" AS first_value, SUM("Revenue ytd") AS second_value',
    'CAST(SUM("Revenue ytd") AS numeric) AS first_value, '
    'SUM("Revenue ytd") AS second_value',
])
async def test_bug10770_repeated_variant_preserves_completed_outputs(projections):
    """Every requested occurrence receives the same completed governed value."""
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source

    bound = _make_derived_time_bound_query(
        derived_name="business_date_year",
        derived_expr="EXTRACT(YEAR FROM sale_date)",
        time_grain="year",
        variant_kind="ytd",
    )
    sql = (
        f"SELECT business_date_year, {projections} "
        "FROM testmodel GROUP BY business_date_year"
    )
    bound.logical_query = parse_sql_to_ir(sql, str(label_id("m-1")))
    assert len(bound.logical_query.select_expressions) == 3
    db = _derived_time_db()
    await attach_fixture_deployed_shape(bound, db)

    rendered = await rewrite_for_source(bound, db)
    ast = sqlglot.parse_one(rendered, read="postgres")
    assert public_outputs(ast) == [
        "business_date_year", "first_value", "second_value",
    ]
    # SQLite provides the owning windows, but lacks EXTRACT. Adapt only the
    # calendar operator; every completed projection and grouping stays intact.
    adapt_extracts(ast)
    with sqlite3.connect(":memory:") as conn:
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount NUMERIC)")
        conn.executemany("INSERT INTO demo.sales VALUES (?,?)", [("2025-01-05",10),("2025-07-09",20),("2026-01-05",40)])
        results = settled(conn.execute(ast.sql(dialect="sqlite")))[1]
    assert sorted(results) == [(2025,30,30),(2026,40,40)]


@pytest.mark.asyncio
async def test_review_grouped_period_having_keeps_completed_values_and_hidden_key():
    """Bug-10786/CG-02: grouped private period HAVING runs after completion."""
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source
    bound = _make_derived_time_bound_query(
        derived_name="business_date", derived_expr="sale_date", time_grain="day", variant_kind="ytd",
    )
    bound.resolved_dimensions = [bound.resolved_dimensions_by_name["business_date"]]
    bound.logical_query = parse_sql_to_ir(
        'SELECT SUM("Revenue ytd") AS running FROM testmodel '
        "GROUP BY business_date HAVING business_date >= DATE '2026-01-02' ORDER BY business_date", str(label_id("m-1")),
    )
    db = _derived_time_db()
    await attach_fixture_deployed_shape(bound, db)
    ast = sqlglot.parse_one(await rewrite_for_source(bound, db), read="postgres")
    assert public_outputs(ast) == ["running"]
    adapt_extracts(ast)
    with sqlite3.connect(":memory:") as conn:
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount NUMERIC)")
        conn.executemany("INSERT INTO demo.sales VALUES (?,?)", [("2026-01-01",100),("2026-01-02",100),("2026-01-03",10)])
        assert settled(conn.execute(ast.sql(dialect="sqlite")))[1] == [(200,), (210,)]


@pytest.mark.asyncio
@pytest.mark.parametrize("predicate,mandatory,expected", [
    ("business_date >= DATE '2026-01-02' AND SUM(\"Revenue\") > 50", False, [(200,)]),
    ("business_date >= DATE '2026-01-03' OR SUM(\"Revenue\") > 50", False, [(100,), (200,), (210,)]),
    ("NOT (business_date < DATE '2026-01-02')", False, [(200,), (210,)]),
    ("business_date >= DATE '2026-01-02'", True, [(100,), (110,)]),
])
async def test_bug10786_hidden_having_preserves_complete_boolean_and_inner_population(predicate, mandatory, expected):
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source
    from src.ir.logical_query import LogicalFilter
    bound = _make_derived_time_bound_query(derived_name="business_date", derived_expr="sale_date", time_grain="day", variant_kind="ytd")
    bound.resolved_dimensions = [bound.resolved_dimensions_by_name["business_date"]]
    if 'SUM("Revenue")' in predicate:
        bound.resolved_measures.append(types.SimpleNamespace(**{**vars(bound.resolved_measures[0]), "id": "base", "name": "Revenue", "variant_kind": None}))
    bound.logical_query = parse_sql_to_ir(f'SELECT SUM("Revenue ytd") AS running FROM testmodel GROUP BY business_date HAVING {predicate} ORDER BY business_date', str(label_id("m-1")))
    if mandatory:
        bound.resolved_filters = [LogicalFilter("business_date", "gte", "2026-01-02", mandatory=True)]
    db = _derived_time_db()
    await attach_fixture_deployed_shape(bound, db)
    ast = sqlglot.parse_one(await rewrite_for_source(bound, db), read="postgres")
    assert public_outputs(ast) == ["running"]
    adapt_extracts(ast)
    with sqlite3.connect(":memory:") as conn:
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount NUMERIC)")
        conn.executemany("INSERT INTO demo.sales VALUES (?,?)", [("2026-01-01",100),("2026-01-02",100),("2026-01-03",10)])
        assert settled(conn.execute(ast.sql(dialect="sqlite")))[1] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("standalone", [False, True])
async def test_bug10804_actual_binder_grouped_bare_completed_ratio_uses_completed_source_owner(standalone):
    """Root live C caller: ordinary bare variant expression must not become a row value."""
    import sqlite3
    import sqlglot
    from unittest.mock import AsyncMock, patch
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import bind_query_to_model
    from src.rewrite.query_rewriter import rewrite_for_source
    fixture = _make_derived_time_bound_query(derived_name="business_date", derived_expr="sale_date", time_grain="day", variant_kind="ytd")
    fixture.resolved_measures.append(types.SimpleNamespace(**{**vars(fixture.resolved_measures[0]), "id": "meas-mtd", "name": "Revenue mtd", "variant_kind": "mtd"}))
    extra = ', "Revenue ytd" AS again' if standalone else ""
    query = parse_sql_to_ir(f'SELECT business_date, "Revenue ytd" / NULLIF("Revenue mtd",0) AS ratio{extra} FROM testmodel GROUP BY business_date ORDER BY business_date', str(label_id("m-1")))
    db = _derived_time_db()
    await attach_fixture_deployed_shape(fixture, db)
    fixture.deployed_shape.measures = fixture.resolved_measures
    fixture.deployed_shape.dimensions = list(fixture.resolved_dimensions_by_name.values())
    fixture.deployed_shape.semantic_programs = []
    fixture.deployed_shape.fact_groups = []
    with patch("src.semantic.binder._load_model", AsyncMock(return_value=fixture.model)), patch("src.semantic.binder.resolve_deployed_shape", AsyncMock(return_value=fixture.deployed_shape)):
        bound = await bind_query_to_model(query, db)
    assert bound.has_passthrough_expressions
    ast = sqlglot.parse_one(await rewrite_for_source(bound, db), read="postgres")
    assert public_outputs(ast) == ["business_date", "ratio", *(["again"] if standalone else [])]
    adapt_extracts(ast)
    with sqlite3.connect(":memory:") as conn:
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount NUMERIC)")
        conn.executemany("INSERT INTO demo.sales VALUES (?,?)", [("2026-01-01",100),("2026-01-02",100),("2026-02-01",10)])
        expected = [("2026-01-01",1), ("2026-01-02",1), ("2026-02-01",21)]
        if standalone:
            expected = [(*row, amount) for row, amount in zip(expected, [100,200,210])]
        assert settled(conn.execute(ast.sql(dialect="sqlite")))[1] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("predicate,expected", [
    ('SUM("Revenue ytd") > 150', [("2026-01-02",200),("2026-01-03",210)]),
    ('running > 150', [("2026-01-02",200),("2026-01-03",210)]),
    ('SUM("Revenue ytd") > 150 OR SUM("Revenue ytd") < 50', [("2026-01-02",200),("2026-01-03",210)]),
    ('SUM("Revenue ytd") > 150 AND SUM("Revenue") > 50', [("2026-01-02",200)]),
])
async def test_bug10784_threshold_filters_completed_daily_values(predicate, expected):
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source
    bound = _make_derived_time_bound_query(
        derived_name="business_date", derived_expr="sale_date", time_grain="day", variant_kind="ytd",
    )
    bound.resolved_dimensions = [bound.resolved_dimensions_by_name["business_date"]]
    if 'SUM("Revenue")' in predicate:
        bound.resolved_measures.append(types.SimpleNamespace(
            **{**vars(bound.resolved_measures[0]), "id": "meas-base", "name": "Revenue", "variant_kind": None},
        ))
    bound.logical_query = parse_sql_to_ir(
        f'SELECT business_date, SUM("Revenue ytd") AS running FROM testmodel GROUP BY business_date HAVING {predicate} ORDER BY business_date', str(label_id("m-1")),
    )
    db = _derived_time_db()
    await attach_fixture_deployed_shape(bound, db)
    rendered = await rewrite_for_source(bound, db)
    ast = sqlglot.parse_one(rendered, read="postgres")
    assert ast.args.get("having") is None
    assert public_outputs(ast) == ["business_date", "running"]
    adapt_extracts(ast)
    with sqlite3.connect(":memory:") as conn:
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount NUMERIC)")
        conn.executemany("INSERT INTO demo.sales VALUES (?,?)", [("2026-01-01",100),("2026-01-02",100),("2026-01-03",10)])
        results = settled(conn.execute(ast.sql(dialect="sqlite")))[1]
    assert results == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("predicate,expected", [
    ("business_date_year = 2026", [(40,)]),
    ("business_date_year = 2025 OR business_date_year = 2026", [(30,),(40,)]),
    ("business_date_year = 2026 OR (business_date_year = 2025 AND business_date_year > 2024)", [(30,),(40,)]),
])
async def test_bug10786_internal_period_key_keeps_public_projection_and_boolean(predicate, expected):
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source
    bound = _make_derived_time_bound_query(derived_name="business_date_year", derived_expr="EXTRACT(YEAR FROM sale_date)", time_grain="year", variant_kind="ytd")
    bound.logical_query = parse_sql_to_ir(f'SELECT SUM("Revenue ytd") AS running FROM testmodel WHERE {predicate} GROUP BY business_date_year ORDER BY business_date_year', str(label_id("m-1")))
    bound.resolved_filters = list(bound.logical_query.filters)
    db = _derived_time_db()
    await attach_fixture_deployed_shape(bound, db)
    rendered = await rewrite_for_source(bound, db)
    ast = sqlglot.parse_one(rendered, read="postgres")
    assert public_outputs(ast) == ["running"]
    adapt_extracts(ast)
    with sqlite3.connect(":memory:") as conn:
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount NUMERIC)")
        conn.executemany("INSERT INTO demo.sales VALUES (?,?)", [("2025-01-05",10),("2025-07-09",20),("2026-01-05",40)])
        assert settled(conn.execute(ast.sql(dialect="sqlite")))[1] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("standalone", [False, True])
async def test_bug10804_two_completed_operands_keep_distinct_periods(standalone):
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source
    bound = _make_derived_time_bound_query(derived_name="business_date", derived_expr="sale_date", time_grain="day", variant_kind="ytd")
    bound.resolved_dimensions = [bound.resolved_dimensions_by_name["business_date"]]
    bound.resolved_measures.append(types.SimpleNamespace(**{
        **vars(bound.resolved_measures[0]), "id":"meas-mtd", "name":"Revenue mtd", "variant_kind":"mtd",
    }))
    projection = 'business_date, SUM("Revenue ytd") / NULLIF(SUM("Revenue mtd"),0) AS ratio'
    if standalone:
        projection += ', SUM("Revenue ytd") AS yearly, SUM("Revenue mtd") AS monthly'
    bound.logical_query = parse_sql_to_ir(f'SELECT {projection} FROM testmodel GROUP BY business_date ORDER BY business_date', str(label_id("m-1")))
    db = _derived_time_db()
    await attach_fixture_deployed_shape(bound, db)
    tree = sqlglot.parse_one(await rewrite_for_source(bound, db), read="postgres")
    adapt_extracts(tree)
    with sqlite3.connect(":memory:") as conn:
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount REAL)")
        conn.executemany("INSERT INTO demo.sales VALUES (?,?)", [("2026-01-01",100),("2026-02-01",20),("2026-02-02",0)])
        _columns, _rows = settled(conn.execute(tree.sql(dialect="sqlite")))
        assert _columns == ["business_date","ratio"] + (["yearly","monthly"] if standalone else [])
        assert _rows == [(date,ratio,*([yearly,monthly] if standalone else [])) for date,ratio,yearly,monthly in [("2026-01-01",1,100,100),("2026-02-01",6,120,20),("2026-02-02",6,120,20)]]


@pytest.mark.asyncio
async def test_heterogeneous_native_period_occurrences_keep_each_statistic():
    """Bug-10775/10792/6229: one variant dependency carries many output statistics."""
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source
    bound = _make_derived_time_bound_query(derived_name="business_date_month", derived_expr="EXTRACT(MONTH FROM sale_date)", time_grain="month", variant_kind="ytd")
    bound.logical_query = parse_sql_to_ir('SELECT business_date_month, AVG("Revenue ytd") AS mean, MIN("Revenue ytd") AS low, MAX("Revenue ytd") AS high, COUNT(DISTINCT "Revenue ytd") AS members FROM testmodel GROUP BY business_date_month ORDER BY business_date_month', str(label_id("m-1")))
    db = _derived_time_db()
    await attach_fixture_deployed_shape(bound, db)
    tree = sqlglot.parse_one(await rewrite_for_source(bound, db), read="postgres")
    adapt_extracts(tree)
    with sqlite3.connect(":memory:") as conn:
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount REAL)")
        conn.executemany("INSERT INTO demo.sales VALUES (?,?)", [("2026-01-01",100)]+[("2026-02-01",0)]*9+[("2026-02-01",None)])
        _columns, _rows = settled(conn.execute(tree.sql(dialect="sqlite")))
        assert _columns == ["business_date_month", "mean", "low", "high", "members"]
        assert _rows == [(1,100,100,100,1),(2,10,0,100,2)]


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_uda", [False, True])
@pytest.mark.parametrize("kind,unit,selected,facts,expected", [
    ("pct_change", "month", 7, [("2026-06-01",100),("2026-07-01",120)], .2),
    ("lead", "month", 6, [("2026-06-01",100),("2026-07-01",120)], 120),
    ("cagr", "year", 2026, [("2025-01-01",100),("2026-01-01",120)], .2),
])
async def test_retained_variant_selected_period_keeps_native_comparison_rows(kind,unit,selected,facts,expected,explicit_uda):
    """Bug-10831: source planning must retain past and future operand rows."""
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source
    bound = _make_derived_time_bound_query(derived_name="period",derived_expr=f"EXTRACT({unit.upper()} FROM sale_date)",time_grain=unit,variant_kind=kind)
    bound.resolved_measures[0].variant_n = 1
    bound.logical_query = parse_sql_to_ir(f'SELECT period,"Revenue {kind}" FROM testmodel WHERE period={selected} GROUP BY period', str(label_id("m-1")))
    bound.resolved_filters = list(bound.logical_query.filters)
    db = _derived_time_db()
    await attach_fixture_deployed_shape(bound, db)
    if explicit_uda:
        period = bound.resolved_dimensions_by_name["period"]
        period.hierarchy_id, period.user_defined_attribute_id = None, label_id("uda-period")
        bound.resolved_measures[0].hierarchy_id = label_id("hier-calendar")
        bound.resolved_measures[0].resolved_date_col_id = label_id("col-business-date")
        bound.deployed_shape.hierarchy_rows = [{"id": label_id("hier-calendar"), "name": "Sale calendar", "dimension_kind": "time", **_ON_SALE_DATE,
            "levels": [{"id": "period-level", "name": unit.title(), "ordinal": 0, "time_unit": unit,
                        "key_attribute_source": "user_defined_attribute", "key_attribute_id": label_id("uda-period")}]}]
    tree = sqlglot.parse_one(await rewrite_for_source(bound, db),read="postgres")
    adapt_extracts(tree)
    with sqlite3.connect(":memory:") as conn:
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount REAL)")
        conn.executemany("INSERT INTO demo.sales VALUES (?,?)",facts)
        rows = settled(conn.execute(tree.sql(dialect="sqlite")))[1]
    assert len(rows)==1 and rows[0][0]==selected
    assert rows[0][1] == pytest.approx(expected)


@pytest.mark.asyncio
async def test_two_year_compound_growth_runs_on_every_admitted_dialect():
    """Bug-11371: the start value n years back is found without a RANGE frame
    with an offset, which Redshift and SQL Server refuse."""
    import re
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source
    bound = _make_derived_time_bound_query(derived_name="period", derived_expr="EXTRACT(YEAR FROM sale_date)",
                                           time_grain="year", variant_kind="cagr")
    bound.resolved_measures[0].variant_n = 2
    bound.logical_query = parse_sql_to_ir('SELECT period,"Revenue cagr" FROM testmodel WHERE period=2026 GROUP BY period', str(label_id("m-1")))
    bound.resolved_filters = list(bound.logical_query.filters)
    db = _derived_time_db()
    await attach_fixture_deployed_shape(bound, db)
    sql = await rewrite_for_source(bound, db)
    for dialect in ("redshift", "tsql", "snowflake", "bigquery", "spark"):
        written = sqlglot.transpile(sql, read="postgres", write=dialect)[0]
        assert not re.search(r"RANGE BETWEEN \d+ PRECEDING", written, re.I), (dialect, written)
    tree = sqlglot.parse_one(sql, read="postgres")
    adapt_extracts(tree)
    with sqlite3.connect(":memory:") as conn:
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount REAL)")
        conn.executemany("INSERT INTO demo.sales VALUES (?,?)",
                         [("2024-01-01", 100), ("2025-01-01", 110), ("2026-01-01", 121)])
        rows = settled(conn.execute(tree.sql(dialect="sqlite")))[1]
    assert len(rows) == 1 and rows[0][0] == 2026
    assert rows[0][1] == pytest.approx(0.1)


@pytest.mark.asyncio
async def test_declared_calendar_levels_keep_full_ytd_context():
    """Bug-10712: an alternate declared calendar key must not reset or trim YTD."""
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source

    bound = _make_derived_time_bound_query(
        derived_name="period_key",
        derived_expr="CAST(EXTRACT(YEAR FROM sale_date)*100+EXTRACT(MONTH FROM sale_date) AS INTEGER)",
        time_grain="month", variant_kind="ytd",
    )
    month = bound.resolved_dimensions[0]
    month.hierarchy_id = None
    year = types.SimpleNamespace(
        id=label_id("dim-year"), name="calendar_year", source_column_id=None,
        user_defined_attribute_id=label_id("uda-business_date_year"), calc_expression=None,
        dimension_kind="time", is_time_dim=True, time_grain="year", hierarchy_id=label_id("hier-calendar"),
    )
    measure = bound.resolved_measures[0]
    measure.hierarchy_id, measure.resolved_date_col_id = label_id("hier-calendar"), label_id("col-business-date")
    bound.resolved_dimensions = [year, month]
    bound.resolved_dimensions_by_name[year.name] = year
    bound.logical_query = parse_sql_to_ir(
        'SELECT calendar_year,period_key,"Revenue ytd" FROM testmodel '
        'WHERE period_key IN (202510,202511,202601,202602) '
        'GROUP BY calendar_year,period_key ORDER BY calendar_year,period_key', str(label_id("m-1")),
    )
    bound.resolved_filters = list(bound.logical_query.filters)
    db = _derived_time_db()
    await attach_fixture_deployed_shape(bound, db)
    bound.deployed_shape.hierarchy_rows = [
        {"id": label_id("hier-calendar"), "name": "Authored figure calendar", "dimension_kind": "time",
         "calendar_type": "standard", "levels": [
             {"id": "calendar-year", "name": "Year", "ordinal": 0, "time_unit": "year",
              "key_attribute_source": "user_defined_attribute", "key_attribute_id": year.user_defined_attribute_id}],
         "date_config": {"source_attribute_source": "physical_column", "source_attribute_id": label_id("col-business-date")}},
        {"id": label_id("hier-packed"), "name": "Alternate declared calendar", "dimension_kind": "time",
         "calendar_type": "standard",
         "date_config": {"source_attribute_source": "physical_column", "source_attribute_id": label_id("col-business-date")},
         "levels": [{"id": "packed-year", "name": "Year", "ordinal": 0, "time_unit": "year",
                     "key_attribute_source": "user_defined_attribute", "key_attribute_id": year.user_defined_attribute_id},
                    {"id": "packed-level", "name": "Month", "ordinal": 1, "time_unit": "month",
                     "key_encoding": "year_month_integer", "key_attribute_source": "user_defined_attribute",
                     "key_attribute_id": month.user_defined_attribute_id}]},
    ]
    tree = sqlglot.parse_one(await rewrite_for_source(bound, db), read="postgres")
    for node in list(tree.find_all(sqlglot.exp.Extract)):
        node.replace(sqlglot.exp.Anonymous(
            this="TEST_" + node.this.name.upper(), expressions=[node.expression.copy()],
        ))
    with sqlite3.connect(":memory:") as conn:
        conn.create_function("TEST_YEAR", 1, lambda value: int(value[:4]))
        conn.create_function("TEST_MONTH", 1, lambda value: int(value[5:7]))
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount REAL)")
        conn.executemany("INSERT INTO demo.sales VALUES(?,?)", [
            ("2025-09-01", 10), ("2025-10-01", 20), ("2025-11-01", 30),
            ("2026-01-01", 100), ("2026-02-01", 200),
        ])
        columns, rows = settled(conn.execute(tree.sql(dialect="sqlite")))
        assert columns == ["calendar_year", "period_key", "Revenue ytd"]
        assert rows == [
            (2025, 202510, 30), (2025, 202511, 60), (2026, 202601, 100), (2026, 202602, 300),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("hierarchy_id", [pytest.param(label_id("hier-calendar"), id="hier-calendar"), None])
async def test_default_date_accumulates_within_each_population(hierarchy_id):
    """Bug-10735: the base's declared date must not partition YTD by each day."""
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source

    bound = _make_derived_time_bound_query(
        derived_name="month", derived_expr="EXTRACT(MONTH FROM sale_date)",
        time_grain="month", variant_kind="ytd",
    )
    month = bound.resolved_dimensions[0]
    date = bound.resolved_dimensions_by_name["business_date"]
    date.hierarchy_id = None
    measure = bound.resolved_measures[0]
    measure.hierarchy_id, measure.resolved_date_col_id = hierarchy_id, label_id("col-business-date")
    cohort = types.SimpleNamespace(
        id=label_id("dim-birth-year"), name="birth_year", source_column_id=label_id("col-birth-year"),
        user_defined_attribute_id=None, calc_expression=None, dimension_kind="regular",
        is_time_dim=False, time_grain=None, hierarchy_id=None,
    )
    bound.resolved_dimensions = [date, month, cohort]
    bound.resolved_dimensions_by_name[cohort.name] = cohort
    bound.logical_query = parse_sql_to_ir(
        'SELECT business_date,month,birth_year,"Revenue ytd" FROM testmodel '
        'GROUP BY business_date,month,birth_year ORDER BY business_date,birth_year', str(label_id("m-1")),
    )
    db = _derived_time_db(include_birth_date=True)
    await attach_fixture_deployed_shape(bound, db)
    # The report's hierarchy supplies its periods even when the variant
    # itself names no hierarchy. Its date remains the base's default date.
    bound.deployed_shape.hierarchy_rows = [{
        "id": label_id("hier-calendar"), "name": "Sale calendar", "dimension_kind": "time",
        **_ON_SALE_DATE,
        "levels": [
            {"id": "sale-year", "name": "Year", "ordinal": 0, "time_unit": "year",
             "key_attribute_source": "user_defined_attribute", "key_attribute_id": label_id("uda-business_date_year")},
            {"id": "sale-month", "name": "Month", "ordinal": 1, "time_unit": "month",
             "key_attribute_source": "user_defined_attribute", "key_attribute_id": month.user_defined_attribute_id},
        ],
    }]
    tree = sqlglot.parse_one(await rewrite_for_source(bound, db), read="postgres")
    for node in list(tree.find_all(sqlglot.exp.Extract)):
        node.replace(sqlglot.exp.Anonymous(
            this="TEST_" + node.this.name.upper(), expressions=[node.expression.copy()],
        ))
    with sqlite3.connect(":memory:") as conn:
        conn.create_function("TEST_YEAR", 1, lambda value: int(value[:4]))
        conn.create_function("TEST_MONTH", 1, lambda value: int(value[5:7]))
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount REAL,birth_year INT)")
        conn.executemany("INSERT INTO demo.sales VALUES(?,?,?)", [
            ("2026-01-01", 10, 2000), ("2026-01-02", 20, 2000),
            ("2026-01-01", 100, 2001), ("2026-01-02", 200, 2001),
            ("2027-01-01", 7, 2000), ("2027-01-01", 70, 2001),
        ])
        columns, rows = settled(conn.execute(tree.sql(dialect="sqlite")))
        assert columns == ["business_date", "month", "birth_year", "Revenue ytd"]
        assert rows == [
            ("2026-01-01", 1, 2000, 10), ("2026-01-01", 1, 2001, 100),
            ("2026-01-02", 1, 2000, 30), ("2026-01-02", 1, 2001, 300),
            ("2027-01-01", 1, 2000, 7), ("2027-01-01", 1, 2001, 70),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("cohort_identity", ["attached", "independent_uda", "same_calendar_uda"])
async def test_explicit_variant_date_anchor_remains_an_axis_beside_an_independent_year(cohort_identity):
    """Bug-10761: an exact declared fact-date anchor is independent of hierarchy attachment."""
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source
    bound = _make_derived_time_bound_query(derived_name="unused_month",derived_expr="EXTRACT(MONTH FROM sale_date)",time_grain="month",variant_kind="ytd")
    date = bound.resolved_dimensions_by_name["business_date"]
    date.hierarchy_id = None
    measure = bound.resolved_measures[0]
    measure.hierarchy_id, measure.resolved_date_col_id = label_id("hier-calendar"), label_id("col-business-date")
    cohort = types.SimpleNamespace(id=label_id("dim-birth-year"),name="birth_year",source_column_id=label_id("col-birth-year"),user_defined_attribute_id=None,calc_expression=None,dimension_kind="time",is_time_dim=True,time_grain="year",hierarchy_id=label_id("hier-birth"))
    if cohort_identity != "attached":
        cohort.source_column_id, cohort.hierarchy_id = None, None
        cohort.user_defined_attribute_id, cohort.calc_expression = label_id("uda-birth-year"), None
        _EXTRA_UDAS["birth-year"] = (
            "EXTRACT(YEAR FROM sale_date)" if cohort_identity == "same_calendar_uda" else "birth_year"
        )
    bound.resolved_dimensions = [date,cohort]
    bound.resolved_dimensions_by_name.update({date.name:date,cohort.name:cohort})
    bound.logical_query = parse_sql_to_ir('SELECT business_date,birth_year,"Revenue ytd" FROM testmodel GROUP BY business_date,birth_year ORDER BY business_date,birth_year', str(label_id("m-1")))
    db = _derived_time_db(include_birth_date=True)
    await attach_fixture_deployed_shape(bound,db)
    if cohort_identity != "attached":
        # The cohort is a level of a declared hierarchy: of the sale calendar
        # (as its year), or of a hierarchy on no date of the figure. The sale
        # calendar keeps the levels the fixture states for it.
        level = {"id": "level-birth", "name": "Year", "ordinal": 0, "time_unit": "year",
                 "key_attribute_source": "user_defined_attribute", "key_attribute_id": label_id("uda-birth-year")}
        rows = [row for row in bound.deployed_shape.hierarchy_rows if row["id"] == label_id("hier-calendar")]
        if cohort_identity == "same_calendar_uda":
            rows = [{**rows[0], "name": "Declared calendar", "levels": [level]}]
        else:
            rows = [{**rows[0], "levels": [
                item for item in rows[0]["levels"] if item["key_attribute_id"] != label_id("uda-birth-year")
            ]}]
            rows.append({"id": label_id("hier-birth"), "name": "Declared calendar", "dimension_kind": "time", "levels": [level]})
        bound.deployed_shape.hierarchy_rows = rows
    tree = sqlglot.parse_one(await rewrite_for_source(bound,db),read="postgres")
    adapt_extracts(tree)
    with sqlite3.connect(":memory:") as conn:
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount REAL,birth_year INT)")
        conn.executemany("INSERT INTO demo.sales VALUES(?,?,?)",[("2026-01-01",10,2000),("2026-01-02",20,2000),("2026-01-01",100,2001),("2026-01-02",200,2001)])
        assert settled(conn.execute(tree.sql(dialect="sqlite")))[1] == (
            [("2026-01-01",2026,110),("2026-01-02",2026,330)] if cohort_identity == "same_calendar_uda" else
            [("2026-01-01",2000,10),("2026-01-01",2001,100),("2026-01-02",2000,30),("2026-01-02",2001,300)]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("distinct_first", [True, False])
async def test_heterogeneous_moving_occurrences_preserve_existing_distinct_admission(distinct_first):
    """Bug-6229: projection order cannot hide an unsupported native statistic."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source
    from src.ir.logical_query import SemanticBindingError
    bound = _make_derived_time_bound_query(derived_name="month", derived_expr="EXTRACT(MONTH FROM sale_date)", time_grain="month", variant_kind="trailing_n")
    projections = ['COUNT(DISTINCT "Revenue trailing_n") AS members', 'SUM("Revenue trailing_n") AS total']
    if not distinct_first:
        projections.reverse()
    bound.logical_query = parse_sql_to_ir('SELECT month, ' + ', '.join(projections) + ' FROM testmodel GROUP BY month', str(label_id("m-1")))
    db = _derived_time_db()
    await attach_fixture_deployed_shape(bound, db)
    with pytest.raises(SemanticBindingError, match="distinct count"):
        await rewrite_for_source(bound, db)


@pytest.mark.asyncio
async def test_a_single_week_level_gives_prior_year_to_date_no_value():
    """Bug-10816: a persisted UDA week has no optional hierarchy_id."""
    import datetime
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source
    bound = _make_derived_time_bound_query(derived_name="proof_iso_week",
        derived_expr="CAST(EXTRACT(ISOYEAR FROM sale_date) AS INTEGER)*100+CAST(EXTRACT(WEEK FROM sale_date) AS INTEGER)",
        time_grain="week", variant_kind="ytd_prior_year")
    week = bound.resolved_dimensions[0]
    week.hierarchy_id, week.user_defined_attribute_id = None, label_id("uda-proof_iso_week")
    measure = bound.resolved_measures[0]
    measure.hierarchy_id, measure.resolved_date_col_id = label_id("hier-iso"), None
    measure.date_dimension_column_id = label_id("col-business-date")
    bound.logical_query = parse_sql_to_ir('SELECT proof_iso_week,"Revenue ytd_prior_year" AS previous FROM testmodel GROUP BY proof_iso_week ORDER BY proof_iso_week', str(label_id("m-1")))
    db = _derived_time_db()
    await attach_fixture_deployed_shape(bound, db)
    bound.deployed_shape.hierarchy_rows = [{"id": label_id("hier-iso"), "name": "Declared ISO", "dimension_kind": "time", "calendar_type": "iso_week", **_ON_SALE_DATE,
        "levels": [{"id": "level-week", "name": "Week", "ordinal": 1, "time_unit": "week",
                    "key_attribute_source": "user_defined_attribute", "key_attribute_id": label_id("uda-proof_iso_week")}]}]
    # An unrelated legacy time field is present on the persona model surface,
    # but its physical table has no governed relation in this fact query.
    unrelated = types.SimpleNamespace(name="date_key", source_column_id=label_id("col-unrelated-date"), is_time_dim=True, time_grain="day", hierarchy_id=None)
    bound.resolved_dimensions_by_name = {"date_key": unrelated, **bound.resolved_dimensions_by_name}
    bound.deployed_shape.columns_by_id[str(label_id("col-unrelated-date"))] = {"id": label_id("col-unrelated-date"), "column_name": "date_key", "model_table_id": label_id("tbl-unrelated"), "data_type": "date"}
    bound.deployed_shape.tables_by_id[str(label_id("tbl-unrelated"))] = {"id": label_id("tbl-unrelated"), "physical_name": "demo.calendar", "alias": "calendar", "table_type": "dimension", "source_id": label_id("src-1")}
    # Bug-11016: "prior year to date" refers to a year level. This hierarchy
    # has one level, a week key; no year is worked out from the key or from
    # the date, so the measure has no value at this level of detail.
    from src.ir.logical_query import MeasureUndefinedAtGrainError
    with pytest.raises(MeasureUndefinedAtGrainError):
        await rewrite_for_source(bound, db)


@pytest.mark.asyncio
@pytest.mark.parametrize("grain,start", [("month", start) for start in range(1,13)] + [("half",1),("half",4)])
async def test_authored_uda_period_uses_explicit_anchor_and_declared_calendar(grain, start):
    """Bug-10817/10829: persisted period UDA + explicit date reaches native source numbers."""
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source
    from src.semantic.snapshot_resolver import SnapshotAuthority
    shifted = f"(sale_date - INTERVAL '{start-1} month')"
    part = f"CAST(EXTRACT(MONTH FROM {shifted}) AS INTEGER)" if grain == "month" else f"CASE WHEN EXTRACT(MONTH FROM {shifted})<=6 THEN 1 ELSE 2 END"
    expression = f"CAST(EXTRACT(YEAR FROM {shifted}) AS INTEGER)*{100 if grain == 'month' else 10}+({part})"
    kind = "prior_month" if grain == "month" else "ytd_prior_year"
    bound = _make_derived_time_bound_query(derived_name="proof_period", derived_expr=expression, time_grain=grain, variant_kind=kind)
    dimension = bound.resolved_dimensions[0]
    dimension.hierarchy_id, dimension.user_defined_attribute_id = None, label_id("uda-proof_period")
    measure = bound.resolved_measures[0]
    measure.hierarchy_id, measure.resolved_date_col_id, measure.date_dimension_column_id = label_id("hier-proof"), None, label_id("col-business-date")
    bound.logical_query = parse_sql_to_ir(f'SELECT proof_period,"Revenue {kind}" AS previous FROM testmodel GROUP BY proof_period ORDER BY proof_period', str(label_id("m-1")))
    db = _derived_time_db()
    await attach_fixture_deployed_shape(bound, db)
    bound.deployed_shape.hierarchy_rows = [{"id":label_id("hier-proof"), "name":"Declared calendar", "dimension_kind":"time", **_ON_SALE_DATE,
        "calendar_type":"standard" if start==1 else "fiscal", "fiscal_year_start_month":start,
        "levels":[{"id":"level-period", "name":grain.title(), "ordinal":0, "time_unit":grain,
                   "key_attribute_source":"user_defined_attribute", "key_attribute_id":label_id("uda-proof_period")}]}]
    if grain == "half":
        # Bug-11016: "prior year to date" refers to a year level. This
        # hierarchy has one level, the half-year; no year is worked out from
        # the date, so the measure has no value at this level of detail.
        from src.ir.logical_query import MeasureUndefinedAtGrainError
        with pytest.raises(MeasureUndefinedAtGrainError):
            await rewrite_for_source(bound, db)
        return
    with patch("src.rewrite.calendar_support.resolve_calendar_serving_shape", new_callable=AsyncMock,
               return_value=(SnapshotAuthority.DEPLOYED, bound.deployed_shape)):
        tree = sqlglot.parse_one(await rewrite_for_source(bound, db), read="postgres")
    # Adapt only date operators absent from SQLite; preserve all owner windows,
    # grouping, calendar arithmetic and output occurrences.
    for node in list(tree.find_all(sqlglot.exp.Sub)):
        if isinstance(node.expression, sqlglot.exp.Interval):
            node.replace(sqlglot.exp.Anonymous(this="TEST_SHIFT", expressions=[node.this.copy(), node.expression.this.copy()]))
    adapt_extracts(tree)
    def stamp(year, offset):
        total = year*12 + start-1 + offset
        return f"{total//12:04d}-{total%12+1:02d}-10"
    facts = [(stamp(2025,offset),value) for offset,value in [(10,10),(11,20),(12,100),(13,200)]] if grain=="month" else [(stamp(year,offset),value) for year,offset,value in [(2025,4,100),(2025,10,200),(2026,1,120),(2026,7,500)]]
    with sqlite3.connect(":memory:") as conn:
        conn.create_function("TEST_SHIFT",2,lambda value,months: f"{(int(value[:4])*12+int(value[5:7])-1-int(months))//12:04d}-{(int(value[:4])*12+int(value[5:7])-1-int(months))%12+1:02d}-{value[8:10]}")
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT,revenue_amount REAL)")
        conn.executemany("INSERT INTO demo.sales VALUES(?,?)",facts)
        expected = [(202511,None),(202512,10),(202601,20),(202602,100)] if grain=="month" else [(20251,None),(20252,None),(20261,100),(20262,300)]
        _columns, _rows = settled(conn.execute(tree.sql(dialect="sqlite")))
        assert _columns == ["proof_period", "previous"]
        assert _rows == expected


@pytest.mark.parametrize("depth", [1, 2])
def test_period_flag_functions_have_supported_native_arity(depth):
    """Bug-12992: Spark requires at least two operands for GREATEST."""
    import sqlglot
    from sqlglot import exp
    from src.rewrite.period_map import PeriodPlan, cell_position_sql

    fields = tuple(types.SimpleNamespace(id=str(i), name=f"level{i}") for i in range(depth))
    day = types.SimpleNamespace(name="business_date")
    plan = PeriodPlan(
        token="native", measure_name="amount", kind="prior_week", n=None,
        hierarchy_name="declared", path=fields, date_dimension=day,
        report_levels={field.name: i for i, field in enumerate(fields)}, reference=0,
    )
    raw = "SELECT " + ", ".join(f"1 AS {field.name}" for field in fields)
    raw += ", CAST('2021-01-04' AS DATE) AS business_date"
    sql = cell_position_sql(plan, raw, range(depth), range(depth), identity_distances=[(0, 1)])
    tree = sqlglot.parse_one(sql, read="postgres")
    assert all(1 + len(node.expressions) >= 2 for node in tree.find_all(exp.Greatest))


def _calculated_variant_db():
    revenue_col = types.SimpleNamespace(
        id=label_id("col-revenue"), column_name="revenue_amount",
        model_table_id=label_id("tbl-sales"), data_type="numeric",
    )
    cost_col = types.SimpleNamespace(
        id=label_id("col-cost"), column_name="cost_amount",
        model_table_id=label_id("tbl-sales"), data_type="numeric",
    )
    date_col = types.SimpleNamespace(
        id=label_id("col-business-date"), column_name="sale_date",
        model_table_id=label_id("tbl-sales"), data_type="date",
    )
    table = types.SimpleNamespace(
        id=label_id("tbl-sales"), physical_name="demo.sales", alias="base",
        table_type="fact", source_id=label_id("src-1"),
    )
    join_res = MagicMock()
    join_res.scalars.return_value.all.return_value = []

    async def _db_execute(stmt):
        text = str(stmt)
        if "hierarchy_definitions" in text.lower():
            r = MagicMock()
            r.first.return_value = ("standard", None)
            r.all.return_value = [("standard", None)]
            return r
        if "user_defined_attribute" in text.lower():
            r = MagicMock()
            r.scalars.return_value.all.return_value = _calendar_udas()
            return r
        if "ModelColumn" in text or "model_column" in text.lower():
            r = MagicMock()
            r.scalars.return_value.all.return_value = [revenue_col, cost_col, date_col]
            return r
        if "ModelTable" in text or "model_table" in text.lower():
            r = MagicMock()
            r.scalars.return_value.all.return_value = [table]
            return r
        if "Join" in text or "join" in text.lower():
            return join_res
        r = MagicMock()
        r.scalars.return_value.all.return_value = []
        r.scalar_one_or_none.return_value = None
        r.all.return_value = []
        r.first.return_value = None
        return r

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=_db_execute)
    db.get = AsyncMock(return_value=None)
    return db


async def _calculated_period_rows(
    kind, facts, *, child_mode=None, selected=None, unit="year", statistic="sum",
    mode="expression_as_written", projection="comparison", predicate="",
):
    import sqlite3
    import sqlglot
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.query_rewriter import rewrite_for_source

    bound = _make_derived_time_bound_query(
        derived_name=f"business_date_{unit}",
        derived_expr=_CALENDAR_PARTS[unit],
        time_grain=unit, variant_kind=kind,
    )
    variant = bound.resolved_measures[0]
    revenue = types.SimpleNamespace(
        id=label_id("meas-revenue"), name="revenue", display_name="revenue",
        default_agg="sum", is_additive=True, measure_type="standard",
        expression=None, calc_agg_mode=None, semi_additive_behavior=None,
        variant_kind=None, variant_n=None, source_column_id=label_id("col-revenue"),
        user_defined_attribute_id=None, calendar_model_table_id=None,
        variant_of_measure_id=None, date_dimension_column_id=label_id("col-business-date"),
        date_dimension_uda_id=None, hierarchy_id=None, is_hidden=False,
    )
    cost = types.SimpleNamespace(
        **{**vars(revenue), "id": label_id("meas-cost"), "name": "cost",
           "display_name": "cost", "source_column_id": label_id("col-cost")},
    )
    margin = types.SimpleNamespace(
        **{**vars(revenue), "id": label_id("meas-margin"), "name": "margin",
           "display_name": "margin", "source_column_id": None, "is_additive": False,
           "measure_type": "calculated",
           "expression": 'safe_div(measure("revenue") - measure("cost"), measure("revenue"))',
           "calc_agg_mode": "expression_as_written"},
    )
    if statistic != "sum" or mode == "per_row_then_aggregate":
        revenue.default_agg = statistic
        margin.expression = 'measure("revenue") * 1'
        margin.calc_agg_mode = mode
    variant.name = "comparison"
    variant.display_name = variant.name
    variant.variant_of_measure_id = margin.id
    variant.source_column_id = None
    variant.is_additive = False
    variant.default_agg = "sum"
    variant.data_type = "numeric"
    variant.date_dimension_column_id = label_id("col-business-date")
    variant.date_dimension_uda_id = None
    variant.hierarchy_id = label_id("hier-calendar")
    measures = [variant, margin, revenue, cost]
    if child_mode:
        measures.append(types.SimpleNamespace(**{
            **vars(margin), "id": label_id("meas-profit"), "name": "profit", "display_name": "profit",
            "expression": 'measure("revenue") - measure("cost")', "calc_agg_mode": child_mode,
        }))
        margin.expression = 'safe_div(measure("profit"), measure("revenue"))'
    bound.deployed_shape = types.SimpleNamespace(measures=measures)

    field = f"business_date_{unit}"
    sql = (
        f"SELECT {projection} FROM testmodel WHERE {field} = {selected}"
        if selected is not None else
        f"SELECT {field}, {projection} FROM testmodel GROUP BY {field} {predicate} ORDER BY {field}"
    )
    bound.logical_query = parse_sql_to_ir(sql, str(label_id("m-1")))
    bound.resolved_filters = list(bound.logical_query.filters)
    bound.resolved_filter_dimensions_by_name = dict(bound.resolved_dimensions_by_name)
    bound.resolved_dimensions = [] if selected is not None else [bound.resolved_dimensions_by_name[field]]
    db = _calculated_variant_db()
    await attach_fixture_deployed_shape(bound, db)
    tree = sqlglot.parse_one(await rewrite_for_source(bound, db), read="postgres")
    adapt_extracts(tree)
    with sqlite3.connect(":memory:") as conn:
        register_extract(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS demo")
        conn.execute("CREATE TABLE demo.sales(sale_date TEXT, revenue_amount REAL, cost_amount REAL)")
        conn.executemany("INSERT INTO demo.sales VALUES (?,?,?)", facts)
        return settled(conn.execute(tree.sql(dialect="sqlite")))[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("child_mode", [None, "per_row_then_aggregate", "expression_as_written"])
@pytest.mark.parametrize("kind, expected", [
    ("prior_year", .4), ("yoy_growth", .2), ("yoy_growth_pct", .5),
    ("pct_change", .5), ("cagr", .5),
])
async def test_calculated_comparison_uses_completed_margins(child_mode, kind, expected):
    facts = [("2025-01-01", 100, 60), ("2026-01-01", 150, 60)]
    rows = await _calculated_period_rows(kind, facts, child_mode=child_mode)
    assert rows[-1] == pytest.approx((2026, expected))
    if child_mode == "per_row_then_aggregate":
        selected = await _calculated_period_rows(kind, facts, child_mode=child_mode, selected=2026)
        assert selected[0] == pytest.approx((expected,))


@pytest.mark.asyncio
async def test_growth_percentage_with_zero_prior_margin_is_empty():
    rows = await _calculated_period_rows("yoy_growth_pct", [
        ("2025-01-01", 100, 100), ("2026-01-01", 150, 60),
    ])
    assert rows[-1] == (2026, None)


@pytest.mark.asyncio
async def test_calculated_running_distinct_counts_each_member_once():
    facts = [("2026-01-01", "A", None), ("2026-01-01", "B", None),
             ("2026-02-01", "B", None), ("2026-02-01", "C", None)]
    options = dict(statistic="count_distinct", unit="month")
    assert await _calculated_period_rows("ytd", facts, **options) == [(1, 2), (2, 3)]
    assert await _calculated_period_rows("ytd", facts, selected=2, **options) == [(3,)]
    prior = await _calculated_period_rows("prior_year", facts + [("2027-01-01", "C", None)],
                                          statistic="count_distinct")
    assert prior[-1] == (2027, 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, statistic, message", [
    ("trailing_n", "count_distinct", "distinct count"), ("ytd", "p90", "cannot be rebuilt"),
])
async def test_calculated_period_rejects_unsupported_input(kind, statistic, message):
    from src.ir.logical_query import SemanticBindingError

    with pytest.raises(SemanticBindingError, match=message):
        await _calculated_period_rows(kind, [], statistic=statistic)


@pytest.mark.asyncio
@pytest.mark.parametrize("functions", [
    ["AVG"], ["SUM"], ["MIN"], ["MAX"],
    ["AVG", "SUM", "MIN", "MAX"], ["MAX", "MIN", "SUM", "AVG"],
])
async def test_row_comparison_preserves_requested_statistics(functions):
    expected = {"AVG": 20, "SUM": 40, "MIN": 10, "MAX": 30}
    projection = ", ".join(f"{fn}(comparison) AS v{fn}" for fn in functions)
    predicate = ""
    if len(functions) > 1:
        projection += ", ROUND(AVG(comparison), 2) AS rounded"
        predicate = "HAVING MIN(comparison) = 10"
    rows = await _calculated_period_rows(
        "prior_year", [("2025-01-01", 10, None), ("2025-01-02", 30, None), ("2026-01-01", 5, None)],
        mode="per_row_then_aggregate", projection=projection, predicate=predicate,
    )
    values = [expected[fn] for fn in functions]
    if predicate:
        values.append(20)
        assert len(rows) == 1
    assert rows[-1] == (2026, *values)


@pytest.mark.asyncio
async def test_calculated_comparison_refuses_unavailable_requested_statistic():
    from src.ir.logical_query import SemanticBindingError

    with pytest.raises(SemanticBindingError, match="an average"):
        await _calculated_period_rows("trailing_n", [], mode="per_row_then_aggregate",
                                      projection="AVG(comparison)")
    with pytest.raises(SemanticBindingError, match="P50 is not supported"):
        await _calculated_period_rows(
            "prior_year", [], projection="PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY comparison)")


@pytest.mark.asyncio
async def test_a_statistic_of_an_as_written_comparison_reads_its_one_value():
    """Bug-19741: one value for each period, so AVG is that value and COUNT is 1;
    a period without a counterpart has no value."""
    rows = await _calculated_period_rows(
        "prior_year", [("2025-01-01", 10, 5), ("2025-01-02", 30, 5), ("2026-01-01", 5, 1)],
        projection="comparison AS own, AVG(comparison) AS v, COUNT(comparison) AS n",
    )
    assert rows == [(2025, None, None, 0), (2026, .75, .75, 1)]
