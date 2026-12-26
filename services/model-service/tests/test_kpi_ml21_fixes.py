"""ML21 (units 017/019) business-outcome tests for the KPI-extras fixes.

Covers F-017-26 (ad-hoc preview trend series). Pure-unit: the gateway call is
mocked so the test asserts the helper's behaviour (real points when a single
grouped query succeeds; honest None when not computable) without a live stack.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest

from src.api import kpis as kpis_mod


@dataclass
class _Ctx:
    calc_agg_mode: str = "automatic"


def _measure(name: str, agg: str = "sum"):
    @dataclass
    class _M:
        name: str
        default_agg: str
    return _M(name=name, default_agg=agg)


@pytest.mark.asyncio
async def test_adhoc_trend_series_builds_points_from_grouped_query(monkeypatch):
    """F-017-26: a single-measure expression with a time dimension returns a
    real per-period series, oldest-first, from one grouped gateway query."""
    captured = {}

    async def fake_router(model_id, sql, bearer, persona_id=None, **kw):
        captured["sql"] = sql
        # Gateway returns newest-first (LIMIT ... ORDER BY period DESC).
        return {
            "rows": [
                {"period": "2026-03-01", "value": 30},
                {"period": "2026-02-01", "value": 20},
                {"period": "2026-01-01", "value": 10},
            ]
        }

    monkeypatch.setattr(kpis_mod, "_execute_via_router", fake_router)

    series = await kpis_mod._build_adhoc_trend_series(
        'measure("Revenue")',
        model_id="m1",
        model_slug="SalesModel",
        bearer="t",
        measure_map={"Revenue": _measure("Revenue")},
        ctx=_Ctx(),
        time_column="order_date",
        trend_period="month",
        filter_where_clause=None,
        n_periods=12,
    )

    assert series is not None
    # Oldest-first for charting.
    assert [p.value for p in series] == [10, 20, 30]
    # One grouped query, canonical PG DATE_TRUNC, single transpile point downstream.
    assert "DATE_TRUNC('month'" in captured["sql"]
    assert "GROUP BY" in captured["sql"]


@pytest.mark.asyncio
async def test_adhoc_trend_series_none_without_time_dimension(monkeypatch):
    """F-017-26: no time dimension → honest None (no misleading sparkline)."""
    async def fake_router(*a, **k):  # pragma: no cover - must not be called
        raise AssertionError("router should not be called without a time column")

    monkeypatch.setattr(kpis_mod, "_execute_via_router", fake_router)

    series = await kpis_mod._build_adhoc_trend_series(
        'measure("Revenue")',
        model_id="m1",
        model_slug="SalesModel",
        bearer="t",
        measure_map={"Revenue": _measure("Revenue")},
        ctx=_Ctx(),
        time_column=None,
        trend_period="month",
        filter_where_clause=None,
        n_periods=12,
    )
    assert series is None


@pytest.mark.asyncio
async def test_adhoc_trend_series_none_for_time_intelligence_expression(monkeypatch):
    """F-017-26: a time-intelligence expression cannot be a single GROUP BY
    select, so the helper returns None rather than a wrong per-period number."""
    async def fake_router(*a, **k):  # pragma: no cover
        raise AssertionError("router should not be called for a TI expression")

    monkeypatch.setattr(kpis_mod, "_execute_via_router", fake_router)

    series = await kpis_mod._build_adhoc_trend_series(
        'pct_change(measure("Revenue"), "month")',
        model_id="m1",
        model_slug="SalesModel",
        bearer="t",
        measure_map={"Revenue": _measure("Revenue")},
        ctx=_Ctx(),
        time_column="order_date",
        trend_period="month",
        filter_where_clause=None,
        n_periods=12,
    )
    assert series is None


@pytest.mark.asyncio
async def test_adhoc_trend_series_refuses_carry_forward(monkeypatch):
    """Carry-forward fills a gap from the period before, which a per-period
    evaluation cannot see, so no series is drawn (L7B-01)."""
    issued: list[str] = []

    async def fake_router(model_id, sql, bearer, **kw):
        issued.append(sql)
        return {"rows": [{"period": "2026-02-01", "value": 310}, {"period": "2026-01-01", "value": 20}]}

    monkeypatch.setattr(kpis_mod, "_execute_via_router", fake_router)
    series = await kpis_mod._build_adhoc_trend_series(
        'measure("Balance")', model_id="m1", model_slug="SalesModel", bearer="t",
        measure_map={"Balance": _measure("Balance")}, ctx=_Ctx(),
        time_column="order_date", trend_period="month", filter_where_clause=None,
        n_periods=12, carry_forward=True,
    )
    assert issued == []
    assert series is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reduction",
    [
        {"at_grain": "day"},
        {"non_additive_agg": "last"},
        {"inner_agg": "sum", "inner_grain": "day", "outer_agg": "avg"},
    ],
    ids=["at_grain", "non_additive_agg", "aggregate_of_aggregate"],
)
async def test_adhoc_trend_series_evaluates_a_reduction_once_per_period(
    monkeypatch, reduction,
):
    """Bug-9479: a reduced KPI's sparkline is the KPI's own compiled reduction
    run once per period, never the grouped per-period SUM (Bug-8570)."""
    issued: list[str] = []
    values = iter([20, 90])

    async def fake_router(model_id, sql, bearer, **kw):
        issued.append(sql)
        if len(issued) == 1:
            return {"rows": [{"period": "2026-02-01T00:00:00"}, {"period": "2026-01-01T00:00:00"}]}
        return {"rows": [{"value": next(values)}]}

    monkeypatch.setattr(kpis_mod, "_execute_via_router", fake_router)
    series = await kpis_mod._build_adhoc_trend_series(
        'measure("Balance")', model_id="m1", model_slug="SalesModel", bearer="t",
        measure_map={"Balance": _measure("Balance")}, ctx=_Ctx(),
        time_column="order_date", trend_period="month", filter_where_clause=None,
        n_periods=12, **reduction,
    )
    assert [p.value for p in series] == [20.0, 90.0]
    assert [p.period for p in series] == ["2026-01-01T00:00:00", "2026-02-01T00:00:00"]
    per_period = issued[1:]
    assert "CAST('2026-01-01 00:00:00' AS TIMESTAMP)" in per_period[0]
    assert "CAST('2026-02-01 00:00:00' AS TIMESTAMP)" in per_period[1]
    # Each per-period statement is the reduction's nested form, not one GROUP BY.
    assert all("FROM (" in sql for sql in per_period)


@pytest.mark.asyncio
async def test_adhoc_reduced_trend_series_refuses_an_unrecognised_period_value(monkeypatch):
    """A period value that is not a plain date or timestamp is never
    interpolated into SQL."""
    issued: list[str] = []

    async def fake_router(model_id, sql, bearer, **kw):
        issued.append(sql)
        return {"rows": [{"period": "2026-02-01'; DROP TABLE x; --"}, {"period": "2026-01-01"}]}

    monkeypatch.setattr(kpis_mod, "_execute_via_router", fake_router)
    series = await kpis_mod._build_adhoc_trend_series(
        'measure("Balance")', model_id="m1", model_slug="SalesModel", bearer="t",
        measure_map={"Balance": _measure("Balance")}, ctx=_Ctx(),
        time_column="order_date", trend_period="month", filter_where_clause=None,
        n_periods=12, non_additive_agg="last",
    )
    assert series is None
    assert len(issued) == 1


@pytest.mark.asyncio
async def test_adhoc_trend_series_none_on_single_point(monkeypatch):
    """F-017-26: a single returned period is not a sparkline → None."""
    async def fake_router(*a, **k):
        return {"rows": [{"period": "2026-03-01", "value": 30}]}

    monkeypatch.setattr(kpis_mod, "_execute_via_router", fake_router)

    series = await kpis_mod._build_adhoc_trend_series(
        'measure("Revenue")',
        model_id="m1",
        model_slug="SalesModel",
        bearer="t",
        measure_map={"Revenue": _measure("Revenue")},
        ctx=_Ctx(),
        time_column="order_date",
        trend_period="month",
        filter_where_clause=None,
        n_periods=12,
    )
    assert series is None


@pytest.mark.asyncio
async def test_concurrent_reduced_previews_share_the_period_request_limit(monkeypatch):
    """F2: discovery and point requests share the slots used by saved KPIs."""
    active = peak = 0
    limiter = asyncio.Semaphore(kpis_mod._PERIOD_CONCURRENCY)
    monkeypatch.setattr(kpis_mod, "_period_sem", limiter)

    async def router(model_id, sql, bearer, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        turn = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_soon(turn.set_result, None)
        try:
            await turn
            if " AS period FROM " in sql:
                return {"rows": [{"period": f"2026-0{month}-01"} for month in range(6, 0, -1)]}
            return {"rows": [{"value": 20}]}
        finally:
            active -= 1

    monkeypatch.setattr(kpis_mod, "_execute_via_router", router)
    # Reserve one slot to represent an in-flight saved-KPI period request.
    async with limiter:
        results = await asyncio.gather(*(
            kpis_mod._build_adhoc_trend_series(
                'measure("Balance")', "m1", "SalesModel", "t",
                {"Balance": _measure("Balance")}, _Ctx(),
                time_column="order_date", trend_period="month",
                filter_where_clause=None, n_periods=6, non_additive_agg="last",
            ) for _ in range(3)
        ))
    assert all(len(series) == 6 for series in results)
    assert peak == kpis_mod._PERIOD_CONCURRENCY - 1
    assert active == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failure", "deadline", "cancel"])
async def test_bug12543_reduced_preview_drains_every_point(monkeypatch, outcome):
    """A returned/abandoned preview leaves no period work or occupied slots."""
    limiter = asyncio.Semaphore(4)
    monkeypatch.setattr(kpis_mod, "_period_sem", limiter)
    active = set()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def router(model_id, sql, bearer, **kwargs):
        if " AS period FROM " in sql:
            return {"rows": [{"period": f"2026-0{month}-01"} for month in range(6, 0, -1)]}
        task = asyncio.current_task()
        active.add(task)
        if len(active) == 4:
            entered.set()
        try:
            await entered.wait()
            if outcome == "failure" and "2026-01-01" in sql:
                raise RuntimeError("one period failed")
            await release.wait()
            return {"rows": [{"value": 20}]}
        finally:
            active.remove(task)

    monkeypatch.setattr(kpis_mod, "_execute_via_router", router)
    preview = asyncio.create_task(kpis_mod._build_adhoc_trend_series(
        'measure("Balance")', "m1", "SalesModel", "t",
        {"Balance": _measure("Balance")}, _Ctx(),
        time_column="order_date", trend_period="month", filter_where_clause=None,
        n_periods=6, non_additive_agg="last", timeout_s=0.05 if outcome == "deadline" else 2,
    ))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if outcome == "cancel":
            preview.cancel()
            with pytest.raises(asyncio.CancelledError):
                await preview
        else:
            assert await asyncio.wait_for(preview, 1) is None
        assert not active
        # A subsequent caller can acquire all capacity immediately.
        for _ in range(4):
            await asyncio.wait_for(limiter.acquire(), 0.1)
        for _ in range(4):
            limiter.release()
    finally:
        release.set()
        preview.cancel()
        await asyncio.gather(preview, return_exceptions=True)


@pytest.mark.asyncio
async def test_bug12543_deadline_includes_waiting_for_discovery_capacity(monkeypatch):
    limiter = asyncio.Semaphore(1)
    monkeypatch.setattr(kpis_mod, "_period_sem", limiter)
    async with limiter:
        result = await asyncio.wait_for(kpis_mod._build_adhoc_trend_series(
            'measure("Balance")', "m1", "SalesModel", "t",
            {"Balance": _measure("Balance")}, _Ctx(), time_column="order_date",
            trend_period="month", filter_where_clause=None, n_periods=6,
            non_additive_agg="last", timeout_s=0.01,
        ), 1)
    assert result is None
