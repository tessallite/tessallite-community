"""Tests for stored KPI history dates and time intelligence evaluation."""
from __future__ import annotations

from datetime import date

import pytest

from shared.semantic.calendar_utils import prior_period_date
from .conftest import kpi_period_offsets, kpi_reference_date_result

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Calendar utils
# ---------------------------------------------------------------------------


class TestPriorPeriodDate:
    def test_prior_year(self):
        assert prior_period_date(date(2024, 6, 15), "year") == date(2023, 6, 15)

    def test_prior_quarter(self):
        assert prior_period_date(date(2024, 6, 15), "quarter") == date(2024, 3, 15)

    def test_prior_month(self):
        assert prior_period_date(date(2024, 6, 15), "month") == date(2024, 5, 15)

    def test_prior_week(self):
        assert prior_period_date(date(2024, 6, 15), "week") == date(2024, 6, 8)

    def test_prior_year_leap_day(self):
        result = prior_period_date(date(2024, 2, 29), "year")
        assert result == date(2023, 2, 28)

    def test_prior_month_end_clamping(self):
        result = prior_period_date(date(2024, 3, 31), "month")
        assert result == date(2024, 2, 29)

    def test_unknown_grain_returns_same(self):
        assert prior_period_date(date(2024, 6, 15), "day") == date(2024, 6, 15)


# ---------------------------------------------------------------------------
# Evaluator fallback for kpi() inside time functions
# ---------------------------------------------------------------------------


class TestEvaluatorTimeFallback:
    """Test the Python evaluator handles time functions it cannot compute."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("expression", "with_hook"), [
        ('prior_period(kpi("Child KPI"), "month")', False),
        ('lag(measure("Revenue"), literal(1), "month")', False),
        ('coalesce(prior_period(measure("Revenue"), "month"), literal(0))', False),
        ('coalesce(prior_period(kpi("Child KPI"), "month"), literal(0))', True),
        ('safe_div(measure("Revenue"), prior_period(kpi("Child KPI"), "month"))', True),
    ])
    async def test_uncomputable_time_comparison_fails_instead_of_returning_no_data(
        self, expression, with_hook,
    ):
        """A time comparison the evaluator cannot compute is an
        evaluation failure. Returning no value would let coalesce or safe_div
        turn it into a plausible number, or show the KPI as having no data.
        """
        import uuid

        from src.api import kpis
        from src.kpi_evaluator import KpiEvaluationError, MeasureValueProvider, _resolve_expression_value

        async def value(name: str) -> float:
            return 42.0

        provider = MeasureValueProvider(get_measure_value=value, get_kpi_value=value)
        if with_hook:
            provider.evaluate_time_intelligence = kpis._build_ti_evaluator(
                uuid.uuid4(), "m", "token", {}, time_column="d",
            )
        with pytest.raises(KpiEvaluationError):
            await _resolve_expression_value(expression, provider)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("expression", "column"), [
        ('prior_period(measure("Revenue"), "month")', None),
        ('prior_period(kpi("Child KPI"), "month")', "business_date"),
    ])
    async def test_binding_an_uncomputable_period_does_not_allow_runtime_fallback(
        self, expression, column,
    ):
        import uuid

        from shared.semantic.kpi_expression import parse_kpi_expression
        from src.api import kpis
        from src.kpi_evaluator import KpiEvaluationError

        node = parse_kpi_expression(expression)
        evaluate = kpis._build_ti_evaluator(uuid.uuid4(), "m", "token", {}, time_column=column)
        token = kpis._kpi_dry_run_sql.set([])
        try:
            assert await evaluate(node) is None
        finally:
            kpis._kpi_dry_run_sql.reset(token)
        with pytest.raises(KpiEvaluationError):
            await evaluate(node)

    @pytest.mark.asyncio
    async def test_prior_period_coalesces_empty_results_only(self, monkeypatch):
        import uuid

        from src.api import kpis
        from src.kpi_evaluator import KpiEvaluationError, MeasureValueProvider, _resolve_expression_value

        async def router(model_id, sql, bearer, **kwargs):
            if reference := kpi_reference_date_result(sql):
                return reference
            if failed:
                raise ValueError("Period query failed")
            return {"rows": [{"value": None}]}

        monkeypatch.setattr(kpis, "_execute_via_router", router)
        provider = MeasureValueProvider(evaluate_time_intelligence=kpis._build_ti_evaluator(
            uuid.uuid4(), "m", "token", {}, time_column="business_date",
        ))
        expression = 'coalesce(prior_period(measure("Revenue"), "month"), literal(0))'
        failed = False
        assert await _resolve_expression_value(expression, provider) == 0
        failed = True
        with pytest.raises(KpiEvaluationError):
            await _resolve_expression_value(expression, provider)

    @pytest.mark.asyncio
    async def test_time_function_no_args_returns_none(self):
        from src.kpi_evaluator import MeasureValueProvider, _resolve_expression_value

        provider = MeasureValueProvider()
        # This will parse but have empty args for the time function
        result = await _resolve_expression_value(
            'measure("Revenue")', provider,
        )
        # measure() with no provider returns None
        assert result is None


@pytest.mark.asyncio
async def test_decomposed_periods_share_the_bound_keep_windows_and_release_on_cancel(monkeypatch):
    """Bug-6664: two evaluations share the existing cap; cancellation frees it."""
    import asyncio
    import uuid
    from types import SimpleNamespace
    from src.api import kpis

    monkeypatch.setattr(kpis,'_period_sem',asyncio.Semaphore(kpis._PERIOD_CONCURRENCY))
    active=peak=cancelled=0
    phase='values'
    windows={}
    started=asyncio.Event()
    blocked=asyncio.Event()
    async def router(model_id,sql,bearer,**kwargs):
        nonlocal active,peak,cancelled
        if reference := kpi_reference_date_result(sql):
            return reference
        start,end=kpi_period_offsets(sql)
        assert end-start==1
        period=-start
        windows.setdefault(str(model_id),[]).append(period)
        assert kwargs['persona_id']=='selected-persona' and kwargs['timeout_s']==7
        active+=1
        peak=max(peak,active)
        try:
            if phase=='cancel':
                if active==kpis._PERIOD_CONCURRENCY:
                    started.set()
                await blocked.wait()
            else:
                await asyncio.sleep((12-period)*0.001)
            return {'rows':[{'value':period+1}]}
        except asyncio.CancelledError:
            cancelled+=1
            raise
        finally:
            active-=1
    monkeypatch.setattr(kpis,'_execute_via_router',router)
    async def evaluate(kind,model_id,periods=12):
        return await kpis._evaluate_ti_decomposed('measure("Revenue")',model_id,'model','fixture-token',
            {'Revenue':SimpleNamespace(default_agg='sum')},ti_type=kind,ti_grain='month',ti_n_periods=periods,
            time_column='business_date',time_window_end_sql="DATE '2026-10-01'",persona_id='selected-persona',timeout_s=7)
    average_model,total_model=uuid.uuid4(),uuid.uuid4()
    average,total=await asyncio.gather(evaluate('moving_avg',average_model),evaluate('trailing_sum',total_model))
    assert (average,total)==(6.5,78.0)
    assert windows[str(average_model)]==list(range(12))
    assert windows[str(total_model)]==list(range(12))
    assert peak==kpis._PERIOD_CONCURRENCY and peak>1
    assert active==0
    phase='cancel'
    task=asyncio.create_task(evaluate('trailing_sum',uuid.uuid4()))
    await asyncio.wait_for(started.wait(),2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert active==0 and cancelled==kpis._PERIOD_CONCURRENCY
    phase='recover'
    assert await asyncio.wait_for(evaluate('trailing_sum',uuid.uuid4(),1),2)==1.0


@pytest.mark.asyncio
async def test_decomposed_period_failure_refuses_the_whole_result(monkeypatch):
    """Bug-6664: a required period failure cannot become a partial aggregate."""
    import asyncio
    import uuid
    from types import SimpleNamespace
    from src.api import kpis
    monkeypatch.setattr(kpis,'_period_sem',asyncio.Semaphore(kpis._PERIOD_CONCURRENCY))
    calls=completed=active=peak=0
    drained=asyncio.Event()
    async def router(*args,**kwargs):
        nonlocal calls,completed,active,peak
        if reference := kpi_reference_date_result(args[1]):
            return reference
        calls+=1
        index=calls
        active+=1
        peak=max(peak,active)
        try:
            await asyncio.sleep(0.001)
            if index==2:
                raise ValueError('required period refused')
            return {'rows':[{'value':100}]}
        finally:
            active-=1
            completed+=1
            if completed==12:
                drained.set()
    monkeypatch.setattr(kpis,'_execute_via_router',router)
    with pytest.raises(ValueError,match='required period refused'):
        await kpis._evaluate_ti_decomposed('measure("Revenue")',uuid.uuid4(),'model','fixture-token',
            {'Revenue':SimpleNamespace(default_agg='sum')},ti_type='trailing_sum',ti_n_periods=12,time_column='business_date')
    await asyncio.wait_for(drained.wait(),2)
    assert calls==completed==12 and active==0
    assert peak<=kpis._PERIOD_CONCURRENCY
