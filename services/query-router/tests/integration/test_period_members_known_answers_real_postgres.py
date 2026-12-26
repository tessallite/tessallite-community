"""Time comparisons are operations on hierarchy members: known answers on PostgreSQL.

Rule (owner decision on Bug-11016): a period is a member of a hierarchy level,
as the model's own rows define it. Members are ordered by the dates they
contain and identified with their parents. A comparison is one of three
operations: a running total inside a parent member, the counterpart inside the
previous parent member (the member with the same own level values), or a
window over calendar periods for rolling values and members for neighbours.

Every query here goes through the product's own parse -> bind -> source SQL
path and is EXECUTED on PostgreSQL. Every expectation is computed separately,
in ``_Oracle``, from the rows a plain SQL statement reads from the source
tables: it never looks at the product's SQL.

Covered: all 20 kinds; a year/quarter/month/day hierarchy written as formulas
of a date column; a fiscal and a retail calendar table; data that starts
mid-year; a whole month with no rows; ISO week 53; 29 February; a slice with
missing periods; a filter on the current period; a month key without its
year; kinds with no reference level; a caller whose model lacks the date.

Requires ``TESSALLITE_VERSIONING_DB_URL`` (``scripts/run-like-ci.sh
query-router`` provides it).

Test escape: periods were computed from the date by arithmetic and no test
built a hierarchy whose levels disagree with the Gregorian calendar.
Guard: this file. Tier: T3 (wrong numbers).
"""
from __future__ import annotations

from datetime import date as Date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from label_ids import label_id
from period_members_fixture import KINDS, compile_source_sql, persona
from period_members_oracle import CAL as _CAL
from period_members_oracle import FISCAL as _FISCAL
from period_members_oracle import FLAG as _FLAG
from period_members_oracle import RETAIL as _RETAIL
from period_members_oracle import UNIT as _UNIT
from period_members_oracle import Oracle as _Oracle
from period_members_oracle import close as _close
from period_members_oracle import source  # noqa: F401  (fixture)
from src.ir.logical_query import MeasureUndefinedAtGrainError, SemanticBindingError


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _check(source, path, shown, kinds, *, slice_fields=(), where="", keep=lambda row: True,
                 prefix="sales", value=None, run=None):
    """Run one report with ``kinds`` and compare every cell with the oracle.

    ``run`` answers the report's model statement on another route (the
    composed route of Bug-11028); by default the source statement runs.
    """
    depth = max(i for i, (f, _) in enumerate(path) if f in shown)
    oracle = _Oracle(source.rows, path[: depth + 1], slice_fields)
    fields = list(slice_fields) + list(shown)
    measures = [f"{prefix}_{kind}" for kind in kinds]
    sql = f"SELECT {', '.join(fields + measures)} FROM shop {where} GROUP BY {', '.join(fields)}"
    if run is None:
        sql = await compile_source_sql(sql, source.schema)
        answer = await source.run(sql)
    else:
        answer = await run(sql)
    assert answer, sql
    assert all(row[c] == 1 for row in answer for c in row if c.startswith(_FLAG)), (
        "every cell of this report holds one member"
    )
    by_cell = {}
    for row in answer:
        cell = (tuple(row[f] for f in slice_fields), tuple(row[f] for f in shown))
        assert cell not in by_cell, f"cell returned twice: {cell}"
        by_cell[cell] = row
    kwargs = {"value": value} if value is not None else {}
    wrong = []
    for kind in kinds:
        expected = oracle.expected(kind, KINDS.get(kind), **kwargs)
        visible = {}
        for (slice_, member), result in expected.items():
            row = dict(zip([f for f, _ in path], member))
            if keep(row):
                visible[(slice_, tuple(row[f] for f in shown))] = result
        assert set(visible) == set(by_cell), (kind, sorted(set(visible) ^ set(by_cell))[:5])
        for cell, result in visible.items():
            got = by_cell[cell][f"{prefix}_{kind}"]
            if not _close(got, result):
                wrong.append((kind, cell, got, result))
    assert not wrong, f"{len(wrong)} cells differ from the source, first: {wrong[:6]}"
    return by_cell


def _kinds_for(path, shown):
    depth = max(i for i, (f, _) in enumerate(path) if f in shown)
    units = [u for _, u in path[: depth + 1]]
    return [k for k in KINDS if k not in _UNIT or _UNIT[k] in units]


@pytest.mark.parametrize("shown", [("y",), ("y", "q"), ("y", "m"), ("y", "q", "m"), ("y", "q", "m", "day")])
async def test_every_kind_on_a_hierarchy_written_as_formulas_of_the_date(source, shown):
    await _check(source, _CAL, shown, _kinds_for(_CAL, shown))


async def test_every_kind_per_region_keeps_each_regions_own_missing_periods(source):
    shown = ("y", "q", "m")
    await _check(source, _CAL, shown, _kinds_for(_CAL, shown), slice_fields=("region",))


@pytest.mark.parametrize("clock_expression", ["CURRENT_DATE", "DATE '2026-05-31'"])
@pytest.mark.parametrize("nested_query", [False, True], ids=["ordinary", "cte"])
async def test_semantic_clock_results_follow_source_date_before_cache_admission(source, monkeypatch, clock_expression, nested_query):
    """Nested calculated attributes stay fresh; a fixed-date attribute can be cached."""
    import src.api.composed_query as qr_composed_query
    import src.api.query_cache as qr_query_cache
    import src.api.query_observation as qr_query_observation
    import src.api.query_parameters as qr_query_parameters
    import src.api.query_result_freshness as qr_query_result_freshness
    import src.api.query_success_log as qr_query_success_log
    import src.api.query_trace as qr_query_trace
    import src.semantic.snapshot_resolver as qr_snapshot_resolver

    import os
    import uuid
    from unittest.mock import AsyncMock

    import period_members_fixture as model
    from sqlalchemy.engine import make_url

    from shared.cache.result_cache import ResultCache
    from shared.db.models import ProjectConnection
    from shared.security.credential_crypto import encrypt_json
    from shared.source_pool import close_all_pools, reset_pool_manager_state
    from src.api import routes
    from src.ir.logical_query import RouteDecision

    monkeypatch.setattr(model, "_UDAS", {
        **model._UDAS,
        label_id("u-reference"): ("reference_day", clock_expression, "date"),
        label_id("u-day"): ("day", "CAST(reference_day AS DATE)", "date"),
    })
    sql, bound, db = await compile_source_sql(
        "SELECT day FROM shop GROUP BY day", source.schema, with_bound=True,
    )
    url = make_url(os.environ["TESSALLITE_VERSIONING_DB_URL"])
    source_connection = ProjectConnection(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        connection_type="postgresql",
        config={"schema": source.schema},
        encrypted_credentials=encrypt_json({
            "host": url.host, "port": url.port or 5432, "database": url.database,
            "user": url.username, "password": url.password,
        }),
    )
    read_model = db.execute

    async def read_connection_or_model(statement):
        columns = getattr(statement, "column_descriptions", ())
        if columns and columns[0].get("entity") is ProjectConnection:
            return model._Result([source_connection])
        return await read_model(statement)

    monkeypatch.setattr(db, "execute", read_connection_or_model)
    db.info = {"tenant_id": "clock-tenant"}
    if nested_query:
        from src.semantic import binder
        from src.rewrite.source_sql import rewrite_for_source

        monkeypatch.setattr(binder, "_load_model", AsyncMock(return_value=bound.model))
        monkeypatch.setattr(binder, "resolve_deployed_shape", AsyncMock(return_value=bound.deployed_shape))
        logical = routes._parse(routes.ExecuteRequest(
            model_id=str(model.label_id("m1")), protocol="jdbc",
            raw_query="WITH days AS (SELECT day FROM shop) SELECT day FROM days GROUP BY day",
        ))
        bound = await binder.bind_query_to_model(logical, db)
        sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    preparation = routes.GovernedQueryPreparation(
        logical_query=bound.logical_query, bound=bound, persona=None,
        field_compatibility=None, compiled_rls=None, rls_policy_hash="",
    )
    decision = RouteDecision("source", sql, "source date expression")
    decision.receipt_id, decision.step_id = str(uuid.uuid4()), str(uuid.uuid4())
    chosen_source = SimpleNamespace(id=uuid.uuid4(), source_type="postgres")
    source_day = "2026-05-31"
    executions = 0

    async def execute(**kwargs):
        nonlocal executions
        executions += 1
        rows = await source.run(kwargs["decision"].rewritten_query.replace(
            "CURRENT_DATE", f"DATE '{source_day}'"))
        return rows, 0, ["day"], chosen_source, 0, kwargs["decision"]

    monkeypatch.setattr(qr_query_cache, "_cache", ResultCache())
    monkeypatch.setattr(qr_query_parameters, "_bind_query_parameters", AsyncMock())
    monkeypatch.setattr(qr_snapshot_resolver, "scalar_total_has_composite", AsyncMock(return_value=False))
    monkeypatch.setattr(qr_composed_query, "_prepare_composed_request", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr('src.api.governed_query._prepare_governed_query', AsyncMock(return_value=preparation))
    monkeypatch.setattr('src.api.governed_query._route_prepared_query', AsyncMock(return_value=decision))
    monkeypatch.setattr(qr_query_observation, "execute_with_observation", execute)
    monkeypatch.setattr(qr_query_trace, "_build_trace", AsyncMock(return_value=routes.PipelineTrace()))
    monkeypatch.setattr(qr_query_result_freshness, "_result_freshness", AsyncMock(return_value=None))
    monkeypatch.setattr(qr_query_success_log, "record_query_cache_hit", AsyncMock(return_value=str(uuid.uuid4())))

    def request():
        return routes.ExecuteRequest(model_id=str(model.label_id("m1")), raw_query=bound.logical_query.raw_query, protocol="jdbc")

    try:
        first = await routes._handle_execute(request(), db, "clock-user", tenant_id="clock-tenant")
        source_day = "2026-06-01"
        second = await routes._handle_execute(request(), db, "clock-user", tenant_id="clock-tenant")
    finally:
        try:
            await close_all_pools()
        finally:
            reset_pool_manager_state()
    assert first.rows == [{"day": Date(2026, 5, 31)}]
    volatile = clock_expression == "CURRENT_DATE"
    assert second.rows == [{"day": Date(2026, 6, 1) if volatile else Date(2026, 5, 31)}]
    assert second.cache_status == (None if volatile else "cache_hit")
    assert executions == (2 if volatile else 1)


async def test_independent_counterparts_keep_nullable_slice_coordinates(source, monkeypatch):
    """Bug-11717: separate counterpart totals must neither multiply nor lose NULL slices."""
    import os
    import period_members_fixture as model
    from period_members_oracle import SOURCE_ROWS
    from sqlalchemy.ext.asyncio import create_async_engine

    monkeypatch.setattr(model, "DIMENSIONS", [*model.DIMENSIONS,
        model._dim("d-segment", "segment", label_id("c-cust")),
    ])
    engine = create_async_engine(os.environ["TESSALLITE_VERSIONING_DB_URL"])
    try:
        async with engine.begin() as connection:
            await connection.execute(text(
                f"UPDATE {source.schema}.sales SET "
                "region = CASE WHEN cust % 3 = 0 THEN NULL ELSE region END, "
                "cust = CASE WHEN cust % 2 = 0 THEN NULL ELSE cust END",
            ))
    finally:
        await engine.dispose()
    source.rows = await source.run(SOURCE_ROWS.format(s=source.schema))
    for row in source.rows:
        row["segment"] = row["cust"]
    fields = ("region", "segment", "y", "q", "m")
    specs = [("sales_ytd_prior_year", "ytd_prior_year", None),
             ("avg_sales_ytd_prior_year", "ytd_prior_year", "avg"),
             ("sales_cagr", "cagr", None)]
    answer = await source.run(await compile_source_sql(
        f"SELECT {', '.join(fields)}, {', '.join(name for name, _, _ in specs)} "
        f"FROM shop GROUP BY {', '.join(fields)}", source.schema,
    ))
    cells = {tuple(row[f] for f in fields): row for row in answer}
    assert len(cells) == len(answer)
    assert {tuple(row[f] is None for f in fields[:2]) for row in answer} == {
        (False, False), (True, False), (False, True), (True, True),
    }
    oracle = _Oracle(source.rows, _CAL[:3], fields[:2])
    for name, kind, reduction in specs:
        kwargs = {"value": lambda rows: sum(r["amount"] for r in rows) / len(rows)} if reduction else {}
        expected = oracle.expected(kind, KINDS.get(kind), **kwargs)
        assert set(cells) == {slice_ + member for slice_, member in expected}
        assert any(value is not None for value in expected.values())
        for (slice_, member), value in expected.items():
            assert _close(cells[slice_ + member][name], value), (name, slice_, member)


@pytest.mark.parametrize("statistic,current,previous", [("p50", 50, 20), ("p90", 58, 28)])
@pytest.mark.parametrize("kind", ["lag", "prior_year"])
async def test_percentile_comparisons_read_finished_period_values(source, monkeypatch, statistic, current, previous, kind):
    """Bug-11292: comparisons preserve the base percentile renderer."""
    import os
    import period_members_fixture as model
    from sqlalchemy.ext.asyncio import create_async_engine

    monkeypatch.setattr(model, "MEASURES", [*model.MEASURES,
        model._measure("latency", agg=statistic),
        model._measure("latency_previous", agg=statistic, kind=kind, base="latency"),
        model._measure("latency_ytd", agg=statistic, kind="ytd", base="latency"),
    ])
    earlier = "2025-01-01" if kind == "lag" else "2024-01-01"
    later = "2025-02-01" if kind == "lag" else "2025-01-01"
    engine = create_async_engine(os.environ["TESSALLITE_VERSIONING_DB_URL"])
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'DELETE FROM {source.schema}.sales'))
            await connection.execute(text(f'INSERT INTO {source.schema}.sales(d,region,amount,cust) VALUES (:d,\'EU\',:amount,1)'),
                                     [{"d": Date.fromisoformat(period), "amount": amount}
                                      for period, amounts in [(earlier, [10, 20, 30]), (later, [40, 50, 60])]
                                      for amount in amounts])
    finally:
        await engine.dispose()
    sql = await compile_source_sql(
        "SELECT y,m,latency,latency_previous FROM shop GROUP BY y,m ORDER BY y,m",
        source.schema,
    )
    rows = await source.run(sql)
    assert len(rows) == 2
    assert rows[0]["latency"] == previous and rows[0]["latency_previous"] is None
    assert rows[1]["latency"] == current and rows[1]["latency_previous"] == previous
    # Keep the unsupported running percentile distinct from a finished-value
    # comparison; the correction must not admit YTD by summing medians.
    with pytest.raises(SemanticBindingError, match="(?i)percentile|quantile|running|aggregate|aggregation"):
        await compile_source_sql("SELECT y,m,latency_ytd FROM shop GROUP BY y,m", source.schema)


@pytest.mark.parametrize("shown", [("fyear",), ("fyear", "fperiod"), ("fyear", "fquarter", "fperiod", "fday")])
async def test_every_kind_on_a_fiscal_calendar_table(source, shown):
    cells = await _check(source, _FISCAL, shown, _kinds_for(_FISCAL, shown))
    if shown == ("fyear",):
        # Fiscal 2021 runs April 2021 to March 2022: its prior year is fiscal 2020.
        fiscal_2020 = sum(r["amount"] for r in source.rows if r["fyear"] == 2020)
        assert cells[((), (2021,))]["sales_prior_year"] == fiscal_2020 > 0


@pytest.mark.parametrize("shown", [("ryear",), ("ryear", "rperiod"), ("ryear", "rperiod", "rweek")])
async def test_every_kind_on_a_retail_calendar_table(source, shown):
    cells = await _check(source, _RETAIL, shown, _kinds_for(_RETAIL, shown))
    if shown == ("ryear", "rperiod", "rweek"):
        # Week 53 of 2020 has no week 53 in the year after: nothing reads it as
        # its prior year, and week 52 of 2021 compares with week 52 of 2020.
        week_53 = sum(r["amount"] for r in source.rows if (r["ryear"], r["rweek"]) == (2020, 53))
        assert week_53 > 0
        assert all(row["sales_prior_year"] != week_53 for row in cells.values())
        assert cells[((), (2021, 12, 52))]["sales_prior_year"] is None


async def test_29_february_has_no_prior_year_and_28_february_has(source):
    shown = ("fyear", "fquarter", "fperiod", "fday")
    cells = await _check(source, _FISCAL, shown, ["prior_year", "ytd_prior_year"])
    feb = {row["fday"]: row for (_, cell), row in cells.items() if cell[:3] == (2023, 4, 11)}
    assert feb[29]["sales_prior_year"] is None and feb[29]["sales_ytd_prior_year"] is None
    feb_28_2023 = sum(r["amount"] for r in source.rows if str(r["d"]) == "2023-02-28")
    assert feb[28]["sales_prior_year"] == feb_28_2023


async def test_data_that_starts_mid_year_compares_month_with_the_same_month(source):
    """October 2021 reads October 2020, the first month that has rows; it is
    not the "first month of its year" compared with January."""
    cells = await _check(source, _CAL, ("y", "m"), ["prior_year"])
    october_2020 = sum(r["amount"] for r in source.rows if (r["y"], r["m"]) == (2020, 10))
    assert cells[((), (2021, 10))]["sales_prior_year"] == october_2020
    assert cells[((), (2021, 1))]["sales_prior_year"] is None


async def test_year_correspondence_requires_unique_identity_at_each_descendant_level(source):
    from src.rewrite.period_map import PeriodPlan, cell_position_sql

    def dimension(name):
        return SimpleNamespace(id=name, name=name)

    plan = PeriodPlan(token="p0", measure_name="prior", kind="prior_year", n=None,
        hierarchy_name="Periods", path=tuple(dimension(n) for n in ("year", "quarter", "month")),
        date_dimension=dimension("day"), report_levels={"year": 0, "quarter": 1, "month": 2}, reference=0,
        identity_fields={1: dimension("quarter_identity"), 2: dimension("month_identity")})
    # The first year's distinct quarters share an identity but contain distinct
    # months. Complete leaf paths are unique; the quarter declaration is not.
    rows = "SELECT * FROM (VALUES " + ",".join(
        f"({y},{y * 10 + q},{y * 100 + m},DATE '{y}-{m:02d}-15',{1 if y == 2025 else q},{m})"
        for y in (2025, 2026, 2027) for q, m in ((1, 1), (2, 4))
    ) + ") AS periods(year,quarter,month,day,quarter_identity,month_identity)"
    result = await source.run(cell_position_sql(plan, rows, [0], identity_references=[0]))
    by_period = {(r["k0"], r["k2"]): r for r in result}
    assert by_period[(2026, 202601)]["undefined0"] == 1
    assert by_period[(2027, 202701)]["undefined0"] == 0
    assert by_period[(2027, 202701)]["cp0"] == by_period[(2026, 202601)]["seq"]
    assert by_period[(2027, 202704)]["cp0"] == by_period[(2026, 202604)]["seq"]


async def test_a_month_with_no_rows_is_not_bridged(source):
    """April 2021 has no rows at all. The model's member list closes up, so
    May follows March as a neighbour; what is never bridged is the missing
    counterpart: May 2022 does not exist, and May 2021 has no prior year."""
    cells = await _check(source, _CAL, ("y", "m"), ["lag", "prior_year"])
    march = sum(r["amount"] for r in source.rows if (r["y"], r["m"]) == (2021, 3))
    assert cells[((), (2021, 5))]["sales_lag"] == march
    assert cells[((), (2021, 5))]["sales_prior_year"] is None


async def test_a_filter_on_the_current_year_keeps_the_prior_year_reachable(source):
    cells = await _check(
        source, _CAL, ("y", "m"), ["prior_year", "ytd", "ytd_prior_year", "lag", "trailing_n"],
        where="WHERE y = 2022", keep=lambda row: row["y"] == 2022,
    )
    assert {cell[0] for _, cell in cells} == {2022}
    assert cells[((), (2022, 10))]["sales_prior_year"] is not None


async def test_an_average_is_rebuilt_over_all_rows_of_the_period(source):
    def average(rows):
        return sum(r["amount"] for r in rows) / Decimal(len(rows))

    await _check(source, _CAL, ("y", "q", "m"), ["ytd", "prior_year", "ytd_prior_year", "lag"],
                 prefix="avg_sales", value=average)


async def test_a_running_distinct_count_counts_each_value_once_per_year(source):
    await _check(source, _CAL, ("y", "q", "m"), ["ytd"], prefix="customers",
                 value=lambda rows: len({r["cust"] for r in rows}))


@pytest.mark.parametrize("path,prefix,slice_fields", [
    (_FISCAL, "fiscal_customers", ()),
    (_FISCAL, "fiscal_customers", ("region",)),
    (_RETAIL, "retail_customers", ()),
])
async def test_a_running_distinct_count_restarts_at_a_calendar_table_year_with_only_the_date(
        source, path, prefix, slice_fields):
    """The year is a column of a calendar table the report does not otherwise
    read: the restart comes from the period map's position for the date."""
    await _check(source, path + [("d", None)], ("d",), ["ytd"], prefix=prefix,
                 slice_fields=slice_fields, value=lambda rows: len({r["cust"] for r in rows}))


async def test_to_date_values_are_empty_for_dates_missing_from_the_calendar(source):
    """Two dates of different fiscal years lose their calendar row: they have
    no fiscal year, so their to-date values are empty and no other date counts
    them (Bug-11672). Expectations come from the rows and calendar alone."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from period_members_fixture import fiscal_row
    from period_members_oracle import _DB_URL

    missing = (Date(2020, 11, 11), Date(2022, 2, 28))
    engine = create_async_engine(_DB_URL)
    async with engine.begin() as conn:
        await conn.execute(
            text(f"DELETE FROM {source.schema}.fcal WHERE date_key IN (:a, :b)"),
            {"a": missing[0], "b": missing[1]},
        )
    await engine.dispose()
    answer = await source.run(await compile_source_sql(
        "SELECT d, fiscal_customers_ytd, fiscal_sales_ytd FROM shop GROUP BY d", source.schema,
    ))
    known = [r for r in source.rows if r["d"] not in missing]
    year = lambda day: fiscal_row(day)[1]  # noqa: E731
    expected = {
        day: (
            len({r["cust"] for r in known if year(r["d"]) == year(day) and r["d"] <= day}),
            sum(r["amount"] for r in known if year(r["d"]) == year(day) and r["d"] <= day),
        )
        for day in {r["d"] for r in known}
    }
    expected.update({day: (None, None) for day in missing})
    assert {
        row["d"]: (row["fiscal_customers_ytd"], row["fiscal_sales_ytd"]) for row in answer
    } == expected


@pytest.mark.parametrize("shown", [("fyear",), ("fyear", "fquarter")])
async def test_a_period_with_an_empty_key_keeps_its_neighbour_values(source, shown):
    """Dates missing from the calendar form one member with an empty fiscal
    key. That member still has its place in the member order, so previous,
    next, trailing and moving values are read for it and around it: the cells
    meet their members with an empty key matching an empty key."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from period_members_oracle import _DB_URL

    missing = (Date(2020, 11, 11), Date(2022, 2, 28))
    engine = create_async_engine(_DB_URL)
    async with engine.begin() as conn:
        await conn.execute(
            text(f"DELETE FROM {source.schema}.fcal WHERE date_key IN (:a, :b)"),
            {"a": missing[0], "b": missing[1]},
        )
    await engine.dispose()
    rows = [
        {**r, **{f: None for f, _ in _FISCAL}} if r["d"] in missing else r for r in source.rows
    ]
    cells = await _check(
        SimpleNamespace(schema=source.schema, rows=rows, run=source.run), _FISCAL, shown,
        ["lag", "lead", "trailing_n", "moving_avg_n", "pct_change"],
    )
    empty = ((), (None,) * len(shown))
    assert cells[empty]["sales_lag"] is not None and cells[empty]["sales_lead"] is not None


async def test_two_report_fields_on_one_period_level_share_the_member_key(source, monkeypatch):
    import period_members_fixture as model

    monkeypatch.setattr(model, "DIMENSIONS", [
        *model.DIMENSIONS,
        model._dim(label_id("d-fyear-alias"), "fyear_alias", label_id("c-fyear"), True),
    ])
    expected_sql = await compile_source_sql(
        "SELECT fyear, fiscal_sales_lag FROM shop GROUP BY fyear", source.schema,
    )
    alias_sql = await compile_source_sql(
        "SELECT fyear, fyear_alias, fiscal_sales_lag FROM shop "
        "GROUP BY fyear, fyear_alias", source.schema,
    )
    expected = await source.run(expected_sql)
    actual = await source.run(alias_sql)
    assert expected and actual
    assert any(row["fiscal_sales_lag"] is not None for row in actual)
    assert {row["fyear"]: row["fiscal_sales_lag"] for row in actual} == {
        row["fyear"]: row["fiscal_sales_lag"] for row in expected
    }
    assert all(row["fyear_alias"] == row["fyear"] for row in actual)


async def test_a_month_key_that_names_one_member_is_answered_without_its_year(source):
    await _check(source, [("ym", "month")], ("ym",), ["lag", "lead", "trailing_n", "moving_avg_n", "pct_change"])


async def test_the_date_itself_on_the_report_follows_the_default_time_hierarchy(source):
    path = _CAL + [("d", None)]
    await _check(source, path, ("d",), ["ytd", "qtd", "mtd", "lag", "trailing_n"])


async def test_the_date_below_a_day_of_the_month_level_is_that_day(source):
    """The fiscal calendar's lowest level is the day of the month, and each of
    its members holds one date. The date on the report is that member under
    another name, so it has the member's counterpart: the same day of the same
    period one fiscal year earlier."""
    path = _FISCAL + [("d", None)]
    cells = await _check(source, path, ("d",), ["prior_year", "ytd_prior_year", "ytd", "lag"],
                         prefix="fiscal_sales")
    of = lambda day: sum(r["amount"] for r in source.rows if r["d"] == day)  # noqa: E731
    assert cells[((), (Date(2021, 10, 5),))]["fiscal_sales_prior_year"] == of(Date(2020, 10, 5))
    assert cells[((), (Date(2021, 10, 21),))]["fiscal_sales_prior_year"] is None


async def test_a_month_without_its_year_is_reported_as_several_members(source):
    sql = await compile_source_sql("SELECT m, sales_lag FROM shop GROUP BY m", source.schema)
    answer = await source.run(sql)
    from src.rewrite.period_operations import unproven_counterpart_note

    mixed = [row for row in answer if any(row[c] > 1 for c in row if c.startswith(_FLAG))]
    assert mixed and all(row["sales_lag"] is None for row in mixed)
    assert unproven_counterpart_note(mixed, list(mixed[0]))
    page = await source.run(await compile_source_sql(
        "SELECT m, sales, sales_lag FROM shop GROUP BY m ORDER BY m LIMIT 1", source.schema,
    ))
    assert page[0]["m"] == 1 and page[0]["sales"] > 0 and page[0]["sales_lag"] is None


async def test_custom_periods_without_a_calendar_allow_neighbours_only(source, monkeypatch):
    import period_members_fixture as model

    monkeypatch.setitem(model.HIERARCHIES[0], "calendar_type", None)
    with pytest.raises(SemanticBindingError, match="published calendar"):
        await compile_source_sql("SELECT y, m, sales_trailing_n FROM shop GROUP BY y, m", source.schema)
    await _check(source, _CAL, ("y", "m"), ["lag", "lead"])


@pytest.mark.parametrize("query", [
    "SELECT y, sales_mtd FROM shop GROUP BY y",                      # kind above its level
    "SELECT y, sales_prior_quarter FROM shop GROUP BY y",
    "SELECT y, m, sales_wtd FROM shop GROUP BY y, m",                # no week level
    "SELECT ryear, rperiod, sales_qtd FROM shop GROUP BY ryear, rperiod",  # no quarter level
    "SELECT ym, sales_ytd FROM shop GROUP BY ym",                    # no year level
])
async def test_a_kind_with_no_reference_level_has_no_value_at_this_grain(source, query):
    with pytest.raises(MeasureUndefinedAtGrainError) as error:
        await compile_source_sql(query, source.schema)
    assert error.value.measures
    # The report holds a period: a different cause from "no date at all".
    assert error.value.cause == MeasureUndefinedAtGrainError.NO_COMPARISON_LEVEL


async def test_period_fields_of_two_hierarchies_are_refused(source):
    with pytest.raises(SemanticBindingError, match="one hierarchy"):
        await compile_source_sql(
            "SELECT y, fperiod, sales_prior_year FROM shop GROUP BY y, fperiod", source.schema,
        )


_EVERY_FIELD = {"d", "region", "y", "q", "m", "day"}


async def test_only_counterpart_operations_need_access_to_the_comparison_field(source, monkeypatch):
    """A list that leaves out the comparison field withholds no column
    (Bug-13076, constitution 1.3a): the comparison gets the unrestricted
    numbers. Column security withholding the field's column refuses only the
    operation that reads it, without naming the field."""
    import copy
    import period_members_fixture as model

    hierarchies = copy.deepcopy(model.HIERARCHIES)
    hierarchies[0]["levels"][2]["attributes"] = [{
        "attribute_id": label_id("c-region"), "attribute_source": "physical_column", "role": "comparison",
    }]
    monkeypatch.setattr(model, "HIERARCHIES", hierarchies)
    query = "SELECT y,m,sales_prior_year FROM shop GROUP BY y,m"
    key = lambda row: (row["y"], row["m"])  # noqa: E731
    listed = await source.run(await compile_source_sql(
        query, source.schema, persona=persona(_EVERY_FIELD - {"region"}),
    ))
    plain = await source.run(await compile_source_sql(query, source.schema))
    assert sorted(listed, key=key) == sorted(plain, key=key) and plain

    withheld = persona(_EVERY_FIELD)
    running = await source.run(await compile_source_sql(
        "SELECT y,m,sales_ytd FROM shop GROUP BY y,m", source.schema,
        persona=withheld, restricted_columns=[label_id("c-region")],
    ))
    assert running and all(row["sales_ytd"] is not None for row in running)
    with pytest.raises(SemanticBindingError) as error:
        await compile_source_sql(
            query, source.schema, persona=withheld, restricted_columns=[label_id("c-region")],
        )
    assert "current access" in str(error.value)
    assert "region" not in str(error.value)


@pytest.fixture
def month_comparison_field(monkeypatch):
    """A published comparison field, separate from the Month level's key."""
    import copy
    import period_members_fixture as model

    hierarchies = copy.deepcopy(model.HIERARCHIES)
    hierarchies[0]["levels"][2]["attributes"] = [{
        "attribute_id": label_id("u-month-position"), "attribute_source": "user_defined_attribute",
        "role": "comparison",
    }]
    monkeypatch.setattr(model, "HIERARCHIES", hierarchies)
    monkeypatch.setattr(model, "_UDAS", {
        **model._UDAS, label_id("u-month-position"): ("month_position", "EXTRACT(MONTH FROM d)", "integer"),
    })
    monkeypatch.setattr(model, "DIMENSIONS", [
        *model.DIMENSIONS, model._dim("d-month-position", "month_position", uda_id=label_id("u-month-position")),
    ])


async def test_own_level_counterpart_does_not_require_unused_comparison_field(
    source, month_comparison_field,
):
    """Bug-11904: whole prior month reads no descendant comparison identity."""
    sql = await compile_source_sql(
        "SELECT y,m,sales_prior_month FROM shop GROUP BY y,m", source.schema,
        persona=persona(_EVERY_FIELD),
    )
    assert "month_position" not in sql
    rows = await source.run(sql)
    expected = _Oracle(source.rows, _CAL[:3]).expected("prior_month", None)
    expected = {(member[0], member[2]): value for (_, member), value in expected.items()}
    assert len(rows) == len(expected)
    for row in rows:
        assert _close(row["sales_prior_month"], expected[(row["y"], row["m"])])
    assert any(row["sales_prior_month"] is not None for row in rows)


async def test_descendant_counterpart_still_binds_the_comparison_field_it_reads(
    source, month_comparison_field,
):
    """Bug-11904: a month below the comparison's year still needs its identity.
    The comparison attribute is read whether or not the persona's list holds it
    (a list withholds no column, Bug-13076)."""
    query = "SELECT y,m,sales_prior_year FROM shop GROUP BY y,m"
    unlisted = await compile_source_sql(query, source.schema, persona=persona(_EVERY_FIELD))
    sql = await compile_source_sql(
        query, source.schema, persona=persona(_EVERY_FIELD | {"month_position"}),
    )
    assert sql == unlisted
    assert "month_position" in sql
    rows = await source.run(sql)
    expected = _Oracle(source.rows, _CAL[:3]).expected("prior_year", None)
    expected = {(member[0], member[2]): value for (_, member), value in expected.items()}
    assert len(rows) == len(expected)
    for row in rows:
        assert _close(row["sales_prior_year"], expected[(row["y"], row["m"])])
    assert any(row["sales_prior_year"] is not None for row in rows)


async def test_a_persona_with_the_hierarchy_and_the_date_gets_the_same_numbers(source):
    """Through the real persona gate: the caller's model holds the date and
    every level, so the answer is the unrestricted one."""
    plain = await source.run(await compile_source_sql(
        "SELECT y, m, sales_prior_year, sales_ytd FROM shop GROUP BY y, m", source.schema,
    ))
    scoped = await source.run(await compile_source_sql(
        "SELECT y, m, sales_prior_year, sales_ytd FROM shop GROUP BY y, m", source.schema,
        persona=persona(_EVERY_FIELD),
    ))
    key = lambda row: (row["y"], row["m"])  # noqa: E731
    assert sorted(scoped, key=key) == sorted(plain, key=key) and len(plain) > 10


@pytest.mark.parametrize("missing", ["d", "q"])
async def test_a_list_without_the_date_or_a_level_changes_no_number(source, missing):
    """Through the real persona gate. A persona's list decides which dimensions
    it publishes and withholds no column (Bug-13076, constitution 1.3a): the
    comparison still works from the date and its levels."""
    query = "SELECT y, m, sales_prior_year FROM shop GROUP BY y, m"
    key = lambda row: (row["y"], row["m"])  # noqa: E731
    listed = await source.run(await compile_source_sql(
        query, source.schema, persona=persona(_EVERY_FIELD - {missing}),
    ))
    plain = await source.run(await compile_source_sql(query, source.schema))
    assert sorted(listed, key=key) == sorted(plain, key=key) and len(plain) > 10


async def test_a_caller_whose_model_lacks_the_date_gets_no_number(source):
    """Column security withholds the date column. The date, and the levels
    computed from it, are not in the caller's scoped model (constitution
    1.3a): a report on those levels fails at binding as fields that do not
    exist, and the comparison measure over a grain that remains is refused
    without naming the date."""
    from fastapi import HTTPException

    scope = persona(_EVERY_FIELD)
    with pytest.raises(HTTPException) as refused:
        await compile_source_sql(
            "SELECT y, m, sales_prior_year FROM shop GROUP BY y, m", source.schema,
            persona=scope, restricted_columns=[label_id("c-d")],
        )
    assert refused.value.status_code == 403
    assert refused.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"
    with pytest.raises(SemanticBindingError) as error:
        await compile_source_sql(
            "SELECT region, sales_prior_year FROM shop GROUP BY region", source.schema,
            persona=scope, restricted_columns=[label_id("c-d")],
        )
    assert "'d'" not in str(error.value)


async def test_row_security_scopes_the_periods_as_well_as_the_values(source):
    """The row-security predicate is injected into every table scan of the
    statement: the cells and the member list. The caller's periods are the
    periods of the rows they may see, so the answer equals the rule applied
    to those rows alone."""
    from shared.security.predicate_compiler import CompiledPredicate
    from src.routing.router import _inject_security_where

    kinds = ["prior_year", "ytd", "ytd_prior_year", "lag", "trailing_n", "prior_quarter"]
    shown = ("y", "q", "m")
    sql = await compile_source_sql(
        f"SELECT {', '.join(shown)}, {', '.join('sales_' + k for k in kinds)} "
        f"FROM shop GROUP BY {', '.join(shown)}", source.schema,
    )
    secured = _inject_security_where(sql, CompiledPredicate(
        sql_expression="\"region\" = 'US'", active_rule_ids=("r1",),
        security_dimension_columns=("region",),
    ))
    assert secured.count("'US'") >= 2, "cells and member list are both scoped"
    answer = {tuple(row[f] for f in shown): row for row in await source.run(secured)}
    visible = [row for row in source.rows if row["region"] == "US"]
    oracle = _Oracle(visible, _CAL[:3])
    assert len(answer) == len({oracle.member(row) for row in visible}) > 5
    for kind in kinds:
        for (_slice, member), expected in oracle.expected(kind, KINDS.get(kind)).items():
            assert _close(answer[member][f"sales_{kind}"], expected), (kind, member)
    # Unrestricted, at least one of these cells is a different number.
    everyone = _Oracle(source.rows, _CAL[:3]).expected("ytd", None)
    assert any(
        not _close(answer[member]["sales_ytd"], value) for (_s, member), value in everyone.items()
        if member in answer
    )


async def test_row_security_scopes_a_running_distinct_count_restarted_by_the_period_map(source):
    """The restart key comes from the period map, joined by the row layer over
    the persona rows (Bug-11673). Row security reaches every scan: the rows,
    and the map at row and at cell level; the answer is the rule applied to
    the visible rows alone."""
    from shared.security.predicate_compiler import CompiledPredicate
    from src.routing.router import _inject_security_where

    from period_members_fixture import fiscal_row

    sql = await compile_source_sql(
        "SELECT d, fiscal_customers_ytd FROM shop GROUP BY d", source.schema,
    )
    secured = _inject_security_where(sql, CompiledPredicate(
        sql_expression="\"region\" = 'US'", active_rule_ids=("r1",),
        security_dimension_columns=("region",),
    ))
    assert secured.count("'US'") >= 3, "rows and both map joins are scoped"
    answer = {row["d"]: row["fiscal_customers_ytd"] for row in await source.run(secured)}
    visible = [row for row in source.rows if row["region"] == "US"]
    year = lambda day: fiscal_row(day)[1]  # noqa: E731
    expected = {
        day: len({r["cust"] for r in visible if year(r["d"]) == year(day) and r["d"] <= day})
        for day in {r["d"] for r in visible}
    }
    assert answer == expected


async def test_prior_quarter_at_month_level_reads_the_month_at_the_same_place(source):
    """October is the first month of a fourth quarter (the fourth-quarter
    months of every year, pooled, are 10, 11, 12); its counterpart in the
    third quarter is that quarter's first month, July. No month number is
    compared with another."""
    cells = await _check(source, _CAL, ("y", "q", "m"), ["prior_quarter", "prior_year"])
    month = lambda y, m: sum(r["amount"] for r in source.rows if (r["y"], r["m"]) == (y, m))  # noqa: E731
    assert cells[((), (2021, 4, 10))]["sales_prior_quarter"] == month(2021, 7) > 0
    assert cells[((), (2021, 4, 11))]["sales_prior_quarter"] == month(2021, 8) > 0
    # Prior year through year > quarter > month: same quarter place, same month place.
    assert cells[((), (2021, 4, 10))]["sales_prior_year"] == month(2020, 10) > 0
    assert cells[((), (2021, 4, 11))]["sales_prior_year"] == month(2020, 11) > 0


async def test_a_history_shorter_than_one_cycle_gives_the_accepted_edge(source):
    """Data from August to December of one year: the third quarter has been
    seen only cut short (August, September), so October, first of its quarter,
    reads August. The number is not special-cased; model health reports it."""
    import types

    from src.rewrite.period_map import PeriodPlan, cell_position_sql

    dims = [types.SimpleNamespace(name=n, id=n) for n in ("y", "q", "m", "d")]
    plan = PeriodPlan(
        token="p0", measure_name="x", kind="prior_quarter", n=None, hierarchy_name="h",
        path=tuple(dims[:3]), date_dimension=dims[3], report_levels={"y": 0, "m": 2},
        reference=1,
    )
    rows = "SELECT * FROM (VALUES " + ", ".join(
        f"(2025, {(m - 1) // 3 + 1}, {m}, DATE '2025-{m:02d}-15')" for m in range(8, 13)
    ) + ") AS v(y, q, m, d)"
    answer = {row["k2"]: row for row in await source.run(cell_position_sql(plan, rows, [1]))}
    assert answer[10]["cp1"] == answer[8]["seq"]
    assert answer[11]["cp1"] == answer[9]["seq"]
    assert answer[12]["cp1"] is None and answer[8]["cp1"] is None


@pytest.mark.parametrize("encode", [
    lambda m: str(m),                       # a number
    lambda m: f"DATE '2000-{13 - m:02d}-01'",  # a value that sorts backwards
    lambda m: "'" + "zyxwvutsrqpo"[m - 1] + "'",  # a name that sorts backwards
])
async def test_positions_do_not_depend_on_how_a_key_is_encoded(source, encode):
    """Only dates and counts are compared. Month keys written as numbers, as
    dates or as names in reverse alphabetical order give the same positions."""
    import types

    from src.rewrite.period_map import PeriodPlan, cell_position_sql

    dims = [types.SimpleNamespace(name=n, id=n) for n in ("y", "m", "d")]
    plan = PeriodPlan(
        token="p0", measure_name="x", kind="prior_year", n=None, hierarchy_name="h",
        path=tuple(dims[:2]), date_dimension=dims[2], report_levels={"y": 0, "m": 1},
        reference=0,
    )
    months = [(2025, m) for m in range(10, 13)] + [(2026, m) for m in range(1, 11)]
    rows = "SELECT * FROM (VALUES " + ", ".join(
        f"({y}, {encode(m)}, DATE '{y}-{m:02d}-15')" for y, m in months
    ) + ") AS v(y, m, d)"
    answer = sorted(await source.run(cell_position_sql(plan, rows, [0])), key=lambda r: r["seq"])
    by_month = dict(zip(months, answer))
    assert by_month[(2026, 10)]["cp0"] == by_month[(2025, 10)]["seq"]
    assert by_month[(2026, 1)]["cp0"] is None
    assert [row["cp0"] for row in answer].count(None) == 12


@pytest.mark.parametrize("kind, adjacent, future_members", [
    ("lag", Date(2020, 12, 31), False),
    ("lead", Date(2021, 1, 5), True),
])
async def test_exact_date_bounds_keep_the_members_needed_by_comparisons(source, kind, adjacent, future_members):
    """An upper date bound prunes a backward read, preserving its predecessor."""
    from src.rewrite.period_composition import PeriodComposition

    selected = Date(2021, 1, 2)
    raw = (
        f"SELECT d, sales_{kind} AS comparison FROM shop "
        "WHERE d >= DATE '2021-01-02' AND d <= DATE '2021-01-02' GROUP BY d"
    )
    composition = PeriodComposition()
    await compile_source_sql(raw, source.schema, period_composition=composition)
    member, = composition.members.values()
    dates = {row["d"] for row in await source.run(member.rows_sql)}
    assert Date(2020, 12, 31) in dates
    assert any(day > selected for day in dates) == future_members

    rows = await source.run(await compile_source_sql(raw, source.schema))
    expected = sum(row["amount"] for row in source.rows if row["d"] == adjacent)
    assert [(row["d"], row["comparison"]) for row in rows] == [(selected, expected)]


async def test_a_period_chosen_only_by_a_filter_gives_the_comparison_its_period(source):
    """A year picked in a report filter or slicer, with no date field on the
    report: the comparison is calculated for that year. The filter is applied
    after the comparison, so the year before stays reachable."""
    total = lambda **want: sum(  # noqa: E731
        r["amount"] for r in source.rows if all(r[k] == v for k, v in want.items())
    )
    rows = await source.run(await compile_source_sql(
        "SELECT SUM(sales) AS sales, SUM(sales_prior_year) AS sales_prior_year, "
        "SUM(sales_ytd) AS sales_ytd, SUM(sales_yoy_growth) AS sales_yoy_growth "
        "FROM shop WHERE y = 2022",
        source.schema,
    ))
    assert len(rows) == 1
    assert rows[0]["sales"] == total(y=2022)
    assert rows[0]["sales_prior_year"] == total(y=2021) > 0
    assert rows[0]["sales_ytd"] == total(y=2022)
    assert rows[0]["sales_yoy_growth"] == total(y=2022) - total(y=2021)

    by_region = await source.run(await compile_source_sql(
        "SELECT region, sales_prior_year FROM shop WHERE y = 2022 GROUP BY region",
        source.schema,
    ))
    assert {r["region"]: r["sales_prior_year"] for r in by_region} == {
        "EU": total(y=2021, region="EU"), "US": total(y=2021, region="US"),
    }

    quarter = await source.run(await compile_source_sql(
        "SELECT SUM(sales_prior_quarter) AS sales_prior_quarter FROM shop "
        "WHERE y = 2021 AND q = 4", source.schema,
    ))
    assert [r["sales_prior_quarter"] for r in quarter] == [total(y=2021, q=3)]


async def test_completed_period_aggregates_keep_postgres_projection_labels(source):
    """Bug-12652: aggregate labels, explicit aliases and duplicate headers survive."""
    sql = await compile_source_sql(
        "SELECT SUM(sales), SUM(sales_prior_year), "
        "SUM(sales_prior_year) AS previous, SUM(sales_prior_year), "
        "ROUND(SUM(sales_prior_year), 0) "
        "FROM shop WHERE y = 2022", source.schema,
    )
    columns, rows = await source.run_positional(sql)
    public = [i for i, name in enumerate(columns) if not name.startswith("_period_")]
    assert [columns[i] for i in public] == ["sum", "sum", "previous", "sum", "round"]
    current = sum(r["amount"] for r in source.rows if r["y"] == 2022)
    previous = sum(r["amount"] for r in source.rows if r["y"] == 2021)
    assert [tuple(row[i] for i in public) for row in rows] == [
        (current, previous, previous, previous, round(previous)),
    ]
    bare = await source.run(await compile_source_sql(
        "SELECT sales_prior_year AS bare FROM shop WHERE y = 2022", source.schema,
    ))
    assert [r["bare"] for r in bare] == [previous]


async def test_no_date_anywhere_on_the_report_still_says_what_to_add(source):
    for query in ("SELECT SUM(sales_prior_year) FROM shop",
                  "SELECT region, sales_prior_year FROM shop WHERE region = 'EU' GROUP BY region"):
        with pytest.raises(MeasureUndefinedAtGrainError, match="needs a date field on the report") as error:
            await compile_source_sql(query, source.schema)
        assert error.value.cause == MeasureUndefinedAtGrainError.NO_PERIOD


async def test_a_trailing_sum_on_an_average_is_refused_and_a_moving_average_answers(source):
    """Bug-11019. A trailing sum adds the periods' values; a sum of averages
    is not an average of the measure. A variant saved before the rule is
    refused when it is read, naming the measure, its aggregation and the
    kinds that are allowed. The moving average of the same measure answers:
    it is the average of the periods' averages."""
    with pytest.raises(SemanticBindingError) as refused:
        await compile_source_sql(
            "SELECT y, m, avg_sales_trailing_n FROM shop GROUP BY y, m", source.schema,
        )
    message = str(refused.value)
    assert "'avg_sales_trailing_n'" in message and "average (avg)" in message
    assert "Moving Average N" in message and "Year to Date" in message

    def average(rows):
        return sum(r["amount"] for r in rows) / Decimal(len(rows))

    await _check(source, _CAL, ("y", "q", "m"), ["moving_avg_n"], prefix="avg_sales",
                 value=average)


# ---------------------------------------------------------------------------
# Bug-11028: the same reports from governed parts. The report cells come from a
# real aggregate table built from the source rows (region, every period field,
# the summed amount); the member lists are today's member statements, run on
# the source; the period operations run over the two staged tables. Every
# number must equal the oracle and the source statement's own answer.
# ---------------------------------------------------------------------------

from src.composition.complex_sql_split import SplitPart  # noqa: E402
from src.composition.period_parts import (  # noqa: E402
    PeriodPartsPlan,
    combine_is_exact,
    prove_cells,
    prove_members,
    render_combine,
    write_cells_statement,
)

from period_members_fixture import MEASURES as _MEASURES  # noqa: E402
from period_members_oracle import SOURCE_ROWS as _SOURCE_ROWS  # noqa: E402

_BASES = {m.name.casefold(): next(b.name for b in _MEASURES if b.id == m.variant_of_measure_id)
          for m in _MEASURES if m.variant_kind}
_AGGREGATIONS = {m.name.casefold(): m.default_agg for m in _MEASURES}
_AGGREGATE_GRAIN = ("region", "y", "q", "m", "day", "ym",
                    "fyear", "fquarter", "fperiod", "fday", "ryear", "rperiod", "rweek")
# Kinds whose combine divides, raises to a power or averages stay on the source.
_COMPOSED_KINDS = [k for k in KINDS if k not in {"yoy_growth_pct", "pct_change", "cagr", "moving_avg_n"}]


async def _write(statement: str) -> None:
    import os

    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(os.environ["TESSALLITE_VERSIONING_DB_URL"])
    try:
        async with engine.begin() as connection:
            await connection.execute(text(statement))
    finally:
        await engine.dispose()


async def _stage(source, name: str, sql: str) -> str:
    """A table of the test schema holding the rows of ``sql``: a working table."""
    import uuid

    relation = f"{name}_{uuid.uuid4().hex[:8]}"
    await _write(f"CREATE TABLE {source.schema}.{relation} AS {sql}")
    return relation


def _cells_from_aggregate(cells_sql: str, aggregate: str, schema: str, security: str = "") -> str:
    """The cells part read from the aggregate: base sums re-added at the report grain."""
    import sqlglot
    from sqlglot import exp

    bases = set(_BASES.values())

    def swap(node):
        if isinstance(node, exp.Table):
            return exp.table_(aggregate, db=schema)
        if isinstance(node, exp.Column) and node.name in bases:
            column = exp.column(f"{node.name}__sum")
            return column if isinstance(node.parent, exp.Sum) else exp.Sum(this=column)
        return node

    statement = sqlglot.parse_one(cells_sql, read="postgres").transform(swap)
    if security:
        statement = statement.where(security)
    return statement.sql(dialect="postgres")


async def _composed_route(source, *, persona_=None, security: str = "", fault: bool = False):
    """A runner that answers a report on the composed route."""
    from shared.security.predicate_compiler import CompiledPredicate
    from src.routing.router import _inject_security_where

    grain = ", ".join(_AGGREGATE_GRAIN)
    aggregate = await _stage(source, "agg", (
        f"SELECT {grain}, SUM(amount) AS sales__sum FROM ({_SOURCE_ROWS.format(s=source.schema)}) AS r "
        f"GROUP BY {grain}"
    ))
    if fault:
        # One wrong stored value: the latest US day holds twice its amount.
        await _write(
            f"UPDATE {source.schema}.{aggregate} SET sales__sum = sales__sum * 2 "
            f"WHERE day = (SELECT MAX(day) FROM {source.schema}.{aggregate} WHERE region = 'US') "
            "AND region = 'US'"
        )
    scope = CompiledPredicate(
        sql_expression=security, active_rule_ids=("r1",), security_dimension_columns=("region",),
    ) if security else None

    async def run(raw: str) -> list[dict]:
        _, bound, _ = await compile_source_sql(raw, source.schema, persona=persona_, with_bound=True)
        composition = bound.source_evidence.period_composition
        combine = composition.combine()
        assert combine is not None
        cells = write_cells_statement(
            raw, dialect="postgres", bases=_BASES, aggregations=_AGGREGATIONS,
            lifted=composition.lifted, selected=composition.selected,
        )
        columns = prove_cells(composition, cells, await compile_source_sql(
            cells.sql, source.schema, persona=persona_,
        ))
        assert columns is not None and combine_is_exact(combine, composition), raw
        relations = [await _stage(source, "cells", (
            "SELECT " + ", ".join(f't."{name}" AS c{i}' for i, name in enumerate(cells.output_names))
            + f" FROM ({_cells_from_aggregate(cells.sql, aggregate, source.schema, security)}) AS t"
        ))]
        members = []
        for member in composition.members.values():
            assert prove_members(member.rows_sql, await compile_source_sql(
                member.model_sql, source.schema, persona=persona_,
            ))
            rows_sql = _inject_security_where(member.rows_sql, scope) if scope else member.rows_sql
            relations.append(await _stage(source, "members", (
                "SELECT " + ", ".join(f't."{name}" AS c{i}' for i, name in enumerate(member.fields))
                + f" FROM ({rows_sql}) AS t"
            )))
            members.append((SplitPart(sql=member.model_sql, output_names=member.fields,
                                      aggregates=(None,) * len(member.fields)), member.relation))
        plan = PeriodPartsPlan(cells=cells, cell_columns=columns, members=tuple(members),
                               combine_sql=combine)
        return await source.run(render_combine(plan, relations, 10 ** 6, schema=source.schema))

    return run


@pytest.mark.parametrize("shown", [("y", "q", "m"), ("y", "q", "m", "day")])
@pytest.mark.parametrize("slice_fields", [(), ("region",)], ids=["total", "per-region"])
async def test_every_exact_kind_answers_the_same_from_an_aggregate_as_from_the_source(
    source, shown, slice_fields,
):
    """Bug-11028: both routes give the oracle's numbers for every composed kind.

    Per region, US has no row on every third date: a cell whose counterpart
    period has rows only in the other period."""
    kinds = [k for k in _kinds_for(_CAL, shown) if k in _COMPOSED_KINDS]
    from_source = await _check(source, _CAL, shown, kinds, slice_fields=slice_fields)
    composed = await _check(source, _CAL, shown, kinds, slice_fields=slice_fields,
                            run=await _composed_route(source))
    assert composed.keys() == from_source.keys()
    assert all(_close(composed[cell][f"sales_{kind}"], from_source[cell][f"sales_{kind}"])
               for cell in composed for kind in kinds)


async def test_week_kinds_answer_the_same_from_an_aggregate_on_a_retail_calendar(source):
    """Bug-11028: week to date and the prior week, composed, on a 4-4-5 calendar."""
    shown = ("ryear", "rperiod", "rweek")
    kinds = [k for k in _kinds_for(_RETAIL, shown) if k in _COMPOSED_KINDS]
    await _check(source, _RETAIL, shown, kinds, run=await _composed_route(source))


async def test_a_filtered_current_year_keeps_its_prior_year_on_the_composed_route(source):
    """Bug-11028: the asked year is applied after the comparison; the cells keep the year before."""
    shown = ("y", "q", "m")
    await _check(source, _CAL, shown, ["prior_year", "ytd", "ytd_prior_year", "lag", "yoy_growth"],
                 where="WHERE y = 2022", keep=lambda row: row["y"] == 2022,
                 run=await _composed_route(source))


async def test_a_period_chosen_only_by_a_filter_composes_with_its_period(source):
    """Bug-11028: a slicer year, not shown, gives the same comparison on both routes."""
    run = await _composed_route(source)
    total = lambda **want: sum(  # noqa: E731
        r["amount"] for r in source.rows if all(r[k] == v for k, v in want.items())
    )
    rows = await run(
        "SELECT SUM(sales) AS sales, SUM(sales_prior_year) AS sales_prior_year, "
        "SUM(sales_ytd) AS sales_ytd, SUM(sales_yoy_growth) AS sales_yoy_growth "
        "FROM shop WHERE y = 2022"
    )
    assert [{k: v for k, v in row.items() if not k.startswith("_")} for row in rows] == [{
        "sales": total(y=2022), "sales_prior_year": total(y=2021),
        "sales_ytd": total(y=2022), "sales_yoy_growth": total(y=2022) - total(y=2021),
    }]
    by_region = await run("SELECT region, sales_prior_year FROM shop WHERE y = 2022 GROUP BY region")
    assert {r["region"]: r["sales_prior_year"] for r in by_region} == {
        "EU": total(y=2021, region="EU"), "US": total(y=2021, region="US"),
    }


async def test_a_persona_with_a_dimension_list_gets_the_same_composed_numbers(source):
    """Bug-11028: through the real persona gate, both parts bind over the caller's model.

    A list that leaves out a level of the hierarchy still answers from the
    date and its levels (Bug-13076), but the member list cannot be asked as
    the caller's own query: that report is answered from the source."""
    from fastapi import HTTPException

    query = "SELECT y, m, sales_prior_year, sales_ytd, sales_lag FROM shop GROUP BY y, m"
    key = lambda row: (row["y"], row["m"])  # noqa: E731
    scoped = persona(_EVERY_FIELD - {"region"})
    plain = await source.run(await compile_source_sql(query, source.schema, persona=scoped))
    composed = await (await _composed_route(source, persona_=scoped))(query)
    assert sorted(composed, key=key) == sorted(plain, key=key) and len(plain) > 10
    without_level = persona(_EVERY_FIELD - {"q"})
    with pytest.raises(HTTPException):
        await (await _composed_route(source, persona_=without_level))(query)


async def test_row_security_scopes_the_composed_cells_and_periods(source):
    """Bug-11028: the aggregate's cells and the source's periods are both the caller's rows."""
    kinds = ["prior_year", "ytd", "ytd_prior_year", "lag", "trailing_n", "prior_quarter"]
    shown = ("y", "q", "m")
    run = await _composed_route(source, security="\"region\" = 'US'")
    answer = {tuple(row[f] for f in shown): row for row in await run(
        f"SELECT {', '.join(shown)}, {', '.join('sales_' + k for k in kinds)} "
        f"FROM shop GROUP BY {', '.join(shown)}"
    )}
    visible = [row for row in source.rows if row["region"] == "US"]
    oracle = _Oracle(visible, _CAL[:3])
    assert len(answer) == len({oracle.member(row) for row in visible}) > 5
    for kind in kinds:
        for (_slice, member), expected in oracle.expected(kind, KINDS.get(kind)).items():
            assert _close(answer[member][f"sales_{kind}"], expected), (kind, member)


async def test_one_wrong_aggregate_value_fails_the_both_routes_comparison(source):
    """Bug-11028 deliberate fault: the comparison with the oracle catches one wrong stored value."""
    shown = ("y", "q", "m")
    kinds = ["ytd", "prior_year", "lag"]
    await _check(source, _CAL, shown, kinds, slice_fields=("region",),
                 run=await _composed_route(source))
    with pytest.raises(AssertionError, match="differ from the source"):
        await _check(source, _CAL, shown, kinds, slice_fields=("region",),
                     run=await _composed_route(source, fault=True))
