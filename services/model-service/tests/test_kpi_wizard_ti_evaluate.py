"""Wizard/formula-path time-intelligence KPI evaluation.

Growth Rate and Moving Window KPIs created through the wizard (and any
formula-editor expression using time-intelligence functions) must evaluate
through the same decomposed-query machinery as business-builder KPIs.

Business outcomes asserted with concrete numbers: a +10% month-over-month
growth must come back as 0.10, a 3-month moving average of 100/200/300
must come back as 200.
"""
from __future__ import annotations

import re
import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from .result_fakes import FakeScalarResult

from src.kpi_compiler import (
    ast_to_expression,
    derive_ti_decomposition,
    expression_has_time_intelligence,
    interval_literal,
)
from shared.semantic.kpi_expression import parse_kpi_expression
from shared.db.models import Dimension, Model

from .conftest import (
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    get_by_class,
    make_mock_db,
    kpi_reference_date_result,
    kpi_period_offsets,
)

# Shim caller_has_role to the token-role decision for these
# mocked-db unit tests (see conftest.kpi_effective_role).
pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("kpi_effective_role", "preview_author")]

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/kpis"

TIME_DIM_ID = uuid.uuid4()


@pytest.mark.asyncio
async def test_reference_date_shared_across_measures_with_proven_binding_isolation():
    """Midnight cannot split measures in one proven KPI source binding."""
    from src.kpi_time_context import active_time_context, bind_time_context

    execute = AsyncMock(side_effect=[
        {"rows": [{"__kpi_reference_day": day}]}
        for day in ("2026-10-31", "2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05")
    ])

    async def reference(context, *, model="model", column="date", persona=None,
                        measure="SUM(amount)", group="sales-group"):
        return await context.reference_sql(
            execute, model, "sales", column, "token", persona_id=persona, select_expr=measure,
            fact_group_id=group,
        )

    with bind_time_context():
        context = active_time_context()
        assert await reference(context) == "DATE '2026-10-31'"
        assert await reference(context, measure="SUM(fee)") == "DATE '2026-10-31'"
        assert execute.await_count == 1
        assert await reference(context, column="other_date") == "DATE '2026-11-01'"
        assert await reference(context, persona="restricted") == "DATE '2026-11-02'"
        assert await reference(context, model="other_model") == "DATE '2026-11-03'"
        assert await reference(context, group="other-group") == "DATE '2026-11-04'"
    with bind_time_context():
        assert await reference(active_time_context()) == "DATE '2026-11-05'"
    assert execute.await_count == 6
    assert all(call.kwargs["force_route"] == "source" for call in execute.await_args_list)


@pytest.mark.asyncio
async def test_reference_date_shared_across_date_fields_only_after_source_proof():
    from src.kpi_time_context import KpiTimeContext

    execute = AsyncMock(side_effect=[
        {"rows": [{"__kpi_reference_day": "2026-11-06"}], "executed_source_id": "source-a"},
        {"rows": [{"__kpi_reference_day": "2026-11-07"}], "executed_source_id": "source-a"},
        {"rows": [{"__kpi_reference_day": "2026-11-07"}], "executed_source_id": "source-b"},
        {"rows": [{"__kpi_reference_day": "2026-11-08"}]},
        {"rows": [{"__kpi_reference_day": "2026-11-09"}]},
    ])
    context = KpiTimeContext()

    async def probe(column, expression):
        return await context.reference_sql(
            execute, "model", "sales", column, "token", select_expr=expression,
        )

    assert await probe("OrderDate", "SUM(Revenue)") == "DATE '2026-11-06'"
    assert await probe("DeliveryDate", "SUM(Revenue)") == "DATE '2026-11-06'"
    assert await probe("ShipDate", "SUM(Revenue)") == "DATE '2026-11-07'"
    assert await probe("BookedDate", "SUM(Revenue)") == "DATE '2026-11-08'"
    assert await probe("PaidDate", "SUM(Revenue)") == "DATE '2026-11-09'"


# ---------------------------------------------------------------------------
# Pure-function tests: derivation, serialisation, interval composition
# ---------------------------------------------------------------------------


class TestIntervalLiteral:
    def test_quarter_multiplies_into_months(self):
        # PostgreSQL rejects INTERVAL '1 quarter' — must become months.
        assert interval_literal(1, "quarter") == "3 months"
        assert interval_literal(2, "quarter") == "6 months"

    def test_week_multiplies_into_days(self):
        assert interval_literal(1, "week") == "7 days"
        assert interval_literal(4, "week") == "28 days"

    def test_singular_and_plural(self):
        assert interval_literal(1, "month") == "1 month"
        assert interval_literal(3, "month") == "3 months"
        assert interval_literal(1, "year") == "1 year"
        assert interval_literal(0, "month") == "0 months"


class TestAstToExpression:
    @pytest.mark.parametrize("expr", [
        'measure("Revenue")',
        'safe_div(measure("Net Sales"), measure("Revenue"))',
        '(measure("Revenue") - measure("Cost"))',
        'coalesce(measure("Revenue"), 0)',
        '(-measure("Refunds"))',
    ])
    def test_round_trip(self, expr):
        ast = parse_kpi_expression(expr)
        serialized = ast_to_expression(ast)
        # Re-parse and re-serialize: stable canonical form
        assert ast_to_expression(parse_kpi_expression(serialized)) == serialized

    def test_number_formatting(self):
        assert ast_to_expression(parse_kpi_expression("literal(3)")) == "literal(3)"
        assert ast_to_expression(parse_kpi_expression("literal(2.5)")) == "literal(2.5)"


class TestDeriveTiDecomposition:
    def test_pct_change_maps_to_growth_pct(self):
        d = derive_ti_decomposition('pct_change(measure("Revenue"), "month")')
        assert d is not None
        assert d.ti_type == "growth_pct"
        assert d.ti_grain == "month"
        assert d.base_expression == 'measure("Revenue")'

    def test_moving_avg_wizard_argument_order(self):
        # The wizard emits (expr, "grain", literal(n)).
        d = derive_ti_decomposition(
            'moving_avg(measure("Revenue"), "month", literal(3))'
        )
        assert d is not None
        assert d.ti_type == "moving_avg"
        assert d.ti_grain == "month"
        assert d.ti_n_periods == 3

    def test_moving_avg_spec_argument_order(self):
        # The spec documents (expr, n, grain) — both orders are honoured.
        d = derive_ti_decomposition('moving_avg(measure("Revenue"), 6, "week")')
        assert d is not None
        assert d.ti_n_periods == 6
        assert d.ti_grain == "week"

    def test_trailing_sum_and_prior_period(self):
        d = derive_ti_decomposition(
            'trailing_sum(measure("Revenue"), "quarter", literal(4))'
        )
        assert d is not None and d.ti_type == "trailing_sum"
        assert d.ti_grain == "quarter" and d.ti_n_periods == 4

        d2 = derive_ti_decomposition('prior_period(measure("Revenue"), "month")')
        assert d2 is not None and d2.ti_type == "prior_period"

    def test_period_to_date_lag_lead_cagr(self):
        assert derive_ti_decomposition(
            'period_to_date(measure("Revenue"), "year")'
        ).ti_type == "period_to_date"
        assert derive_ti_decomposition(
            'fiscal_period_to_date(measure("Revenue"), "year")'
        ).ti_type == "fiscal_period_to_date"
        assert derive_ti_decomposition(
            'lag(measure("Revenue"), 2, "month")'
        ).ti_type == "lag"
        assert derive_ti_decomposition(
            'lead(measure("Revenue"), 1, "month")'
        ).ti_type == "lead"
        assert derive_ti_decomposition(
            'cagr(measure("Revenue"), 3)'
        ).ti_type == "cagr"

    def test_complex_base_expression_preserved(self):
        d = derive_ti_decomposition(
            'pct_change(safe_div(measure("Net Sales"), measure("Revenue")), "month")'
        )
        assert d is not None
        assert d.base_expression == 'safe_div(measure("Net Sales"), measure("Revenue"))'

    def test_nested_ti_not_decomposable_here(self):
        # TI inside arithmetic goes through the Python pipeline hook instead.
        assert derive_ti_decomposition(
            '(pct_change(measure("Revenue"), "month") * 100)'
        ) is None
        assert expression_has_time_intelligence(
            '(pct_change(measure("Revenue"), "month") * 100)'
        )

    def test_kpi_ref_inside_ti_stays_on_python_path(self):
        assert derive_ti_decomposition(
            'pct_change(kpi("Conversion Rate"), "month")'
        ) is None

    def test_non_ti_expression_returns_none(self):
        assert derive_ti_decomposition('measure("Revenue")') is None
        assert not expression_has_time_intelligence('measure("Revenue")')


# ---------------------------------------------------------------------------
# Endpoint-level tests (mocked router) — business outcomes per KPI type
# ---------------------------------------------------------------------------


def _kpi(
    *,
    name: str = "Test KPI",
    expression: str = 'measure("Revenue")',
    kpi_type: str | None = None,
    time_dimension_id: uuid.UUID | None = None,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        name=name,
        display_name=name,
        description=None,
        display_folder=None,
        value_measure_id=None,
        goal_measure_id=None,
        status_expression=None,
        status_graphic="Traffic Light",
        trend_graphic="Standard Arrow",
        weight=1.0,
        parent_kpi_id=None,
        certification_status="certified",
        owner_user_id=None,
        created_at=NOW,
        updated_at=NOW,
        expression=expression,
        kpi_type=kpi_type,
        calc_agg_mode="automatic",
        inner_agg=None,
        inner_grain=None,
        outer_agg=None,
        at_grain=None,
        non_additive_agg=None,
        carry_forward=False,
        target_type=None,
        target_value=None,
        target_measure_id=None,
        target_expression=None,
        target_period=None,
        direction="higher_is_better",
        presentation_type=None,
        presentation_meta=None,
        trend_period="month",
        trend_threshold=0.01,
        trend_sparkline_periods=12,
        format_token=None,
        format_custom=None,
        unit_label=None,
        null_display_value="N/A",
        indicator_type=None,
        time_dimension_id=time_dimension_id,
        snapshot_frequency=None,
        snapshot_retention=None,
        created_by=None,
        is_deployed=False,
        deployed_at=None,
        evaluation_order=None,
        replacement_id=None,
        business_definition=None,
    )


def _time_dim() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=TIME_DIM_ID,
        model_id=TEST_MODEL_ID,
        name="business_date",
        is_time_dim=True,
    )


def _model() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="acme_sales",
        fiscal_year_start_month=None,
    )


def _db_for(kpi, model):
    db = make_mock_db()
    time_dim = _time_dim()

    async def side_get(cls, obj_id):
        if obj_id == kpi.id:
            return kpi
        if obj_id == TEST_MODEL_ID:
            return model
        if obj_id == TIME_DIM_ID:
            return time_dim
        return None

    db.get = AsyncMock(side_effect=side_get)
    return db


def _start_interval_months(query: str) -> int | None:
    """Months offset in the period start bound of a decomposed period query."""
    return -kpi_period_offsets(query)[0]


@pytest.mark.asyncio
async def test_growth_rate_kpi_evaluates_correct_growth(client):
    """+10% MoM revenue growth -> value 0.10 (wizard Growth Rate type)."""
    kpi = _kpi(
        expression='pct_change(measure("Revenue"), "month")',
        kpi_type="growth_rate",
        time_dimension_id=TIME_DIM_ID,
    )
    db = _db_for(kpi, _model())
    executed: list[str] = []

    async def mock_execute(model_id, query, bearer, timeout_s=30.0, **kwargs):
        if reference := kpi_reference_date_result(query):
            return reference
        executed.append(query)
        # Prior period window is shifted back one month
        if "- INTERVAL '1 month'" in query:
            return {"rows": [{"value": 1000.0}]}
        return {"rows": [{"value": 1100.0}]}

    with patch("src.api.kpis.get_tenant_db", async_gen_from(db)), \
         patch("src.api.kpis._execute_via_router", side_effect=mock_execute):
        resp = await client.post(f"{PREFIX}/{kpi.id}/evaluate?deployed_only=false")
    assert resp.status_code == 200
    data = resp.json()
    assert data["value"] == pytest.approx(0.10)
    # Every emitted query must be a simple bounded aggregate (no window fns)
    for q in executed:
        assert "OVER (" not in q.upper()
        assert '"business_date"' in q


@pytest.mark.asyncio
async def test_moving_window_kpi_evaluates_correct_average(client):
    """3-month moving average of 100/200/300 -> 200 (wizard Moving Window type)."""
    kpi = _kpi(
        expression='moving_avg(measure("Revenue"), "month", literal(3))',
        kpi_type="moving_window",
        time_dimension_id=TIME_DIM_ID,
    )
    db = _db_for(kpi, _model())
    per_period = {0: 300.0, 1: 200.0, 2: 100.0}
    executed: list[str] = []

    async def mock_execute(model_id, query, bearer, timeout_s=30.0, **kwargs):
        if reference := kpi_reference_date_result(query):
            return reference
        executed.append(query)
        months = _start_interval_months(query)
        assert months in per_period, f"Unexpected period query: {query}"
        return {"rows": [{"value": per_period[months]}]}

    with patch("src.api.kpis.get_tenant_db", async_gen_from(db)), \
         patch("src.api.kpis._execute_via_router", side_effect=mock_execute):
        resp = await client.post(f"{PREFIX}/{kpi.id}/evaluate?deployed_only=false")
    assert resp.status_code == 200
    assert resp.json()["value"] == pytest.approx(200.0)
    assert len(executed) == 3
    assert {_start_interval_months(query) for query in executed} == {0, 1, 2}


@pytest.mark.asyncio
async def test_moving_window_quarter_grain_emits_valid_intervals(client):
    """Quarter-grain windows must use month intervals (INTERVAL '3 months'),
    never the invalid PostgreSQL form INTERVAL 'n quarter'."""
    kpi = _kpi(
        expression='moving_avg(measure("Revenue"), "quarter", literal(2))',
        kpi_type="moving_window",
        time_dimension_id=TIME_DIM_ID,
    )
    db = _db_for(kpi, _model())
    executed: list[str] = []

    async def mock_execute(model_id, query, bearer, timeout_s=30.0, **kwargs):
        if reference := kpi_reference_date_result(query):
            return reference
        executed.append(query)
        return {"rows": [{"value": 50.0}]}

    with patch("src.api.kpis.get_tenant_db", async_gen_from(db)), \
         patch("src.api.kpis._execute_via_router", side_effect=mock_execute):
        resp = await client.post(f"{PREFIX}/{kpi.id}/evaluate?deployed_only=false")
    assert resp.status_code == 200
    assert resp.json()["value"] == pytest.approx(50.0)
    assert executed, "decomposed period queries must have been issued"
    for q in executed:
        assert re.search(r"INTERVAL '\d+ quarters?'", q) is None
        assert "months'" in q


@pytest.mark.asyncio
async def test_nested_ti_expression_evaluates_via_python_hook(client):
    """pct_change(...) * 100 — nested TI resolves through the provider hook."""
    kpi = _kpi(
        expression='pct_change(measure("Revenue"), "month") * 100',
        time_dimension_id=TIME_DIM_ID,
    )
    db = _db_for(kpi, _model())

    async def mock_execute(model_id, query, bearer, timeout_s=30.0, **kwargs):
        if reference := kpi_reference_date_result(query):
            return reference
        if "- INTERVAL '1 month'" in query:
            return {"rows": [{"value": 1000.0}]}
        return {"rows": [{"value": 1100.0}]}

    with patch("src.api.kpis.get_tenant_db", async_gen_from(db)), \
         patch("src.api.kpis._execute_via_router", side_effect=mock_execute):
        resp = await client.post(f"{PREFIX}/{kpi.id}/evaluate?deployed_only=false")
    assert resp.status_code == 200
    assert resp.json()["value"] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_ti_kpi_without_time_dimension_gives_clear_error(client):
    kpi = _kpi(
        expression='pct_change(measure("Revenue"), "month")',
        kpi_type="growth_rate",
        time_dimension_id=None,
    )
    db = _db_for(kpi, _model())

    with patch("src.api.kpis.get_tenant_db", async_gen_from(db)), \
         patch("src.api.kpis._execute_via_router",
               AsyncMock(side_effect=AssertionError("must not execute SQL"))):
        resp = await client.post(f"{PREFIX}/{kpi.id}/evaluate?deployed_only=false")
    assert resp.status_code == 200
    data = resp.json()
    assert data["value"] is None
    assert "time dimension" in (data["status_label"] or "").lower()


@pytest.mark.asyncio
async def test_prior_period_target_expression_evaluates(client):
    """Wizard 'Prior period value' target: value 1100 vs prior 1000 target."""
    kpi = _kpi(
        expression='measure("Revenue")',
        kpi_type="simple_measure",
        time_dimension_id=TIME_DIM_ID,
    )
    kpi.target_type = "expression"
    kpi.target_expression = 'prior_period(measure("Revenue"), "month")'
    db = _db_for(kpi, _model())

    async def mock_execute(model_id, query, bearer, timeout_s=30.0, **kwargs):
        if reference := kpi_reference_date_result(query):
            return reference
        if "- INTERVAL '1 month'" in query:
            return {"rows": [{"value": 1000.0}]}
        return {"rows": [{"value": 1100.0}]}

    with patch("src.api.kpis.get_tenant_db", async_gen_from(db)), \
         patch("src.api.kpis._execute_via_router", side_effect=mock_execute):
        resp = await client.post(f"{PREFIX}/{kpi.id}/evaluate?deployed_only=false")
    assert resp.status_code == 200
    data = resp.json()
    assert data["value"] == pytest.approx(1100.0)
    assert data["target"] == pytest.approx(1000.0)
    # 110% of prior period with higher_is_better -> On Track
    assert data["status"] == 1


# ---------------------------------------------------------------------------
# Ad-hoc preview (wizard live preview path)
# ---------------------------------------------------------------------------


class _ScalarResult:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return FakeScalarResult(self._items)

    def all(self):
        return list(self._items)

    def scalar_one_or_none(self):
        """Support the UserAccessBinding probe in ensure_project_model_access."""
        items = list(self._items)
        if not items:
            return None
        if len(items) == 1:
            return items[0]
        return items[0]

    def first(self):
        """Support the bootstrap existence probe in require_role."""
        items = list(self._items)
        return items[0] if items else None


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse_order", [False, True])
@pytest.mark.parametrize("source_scope", ["independent-sources", "bound-group", "common-source", "nested-common-source"])
async def test_batch_time_periods_follow_each_measure_source_date(client, reverse_order, source_scope):
    """Each source's first date fixes its KPI periods for the whole request."""
    from datetime import date
    from sqlalchemy import text
    from .integration.test_kpi_period_and_semi_additive_values_db import _DB_URL, _seeded_schema
    from .test_kpi_evaluate import _measure
    from .conftest import app
    from src.api import kpis

    if not _DB_URL:
        pytest.skip("requires disposable PostgreSQL")
    common_group = source_scope == "bound-group"
    common_source = source_scope != "independent-sources"
    nested = source_scope == "nested-common-source"
    revenue_source_id, cost_source_id = str(uuid.uuid4()), str(uuid.uuid4())
    revenue = _kpi(expression='period_to_date(measure("Revenue"), "month")',
                   time_dimension_id=TIME_DIM_ID)
    cost = _kpi(expression='period_to_date(measure("Cost"), "month")',
                time_dimension_id=TIME_DIM_ID)
    requested = [revenue, cost]
    if reverse_order:
        requested.reverse()
    repeated = _kpi(expression=requested[0].expression, time_dimension_id=TIME_DIM_ID)
    requested.append(repeated)
    if nested:
        requested = [_kpi(expression=f"{requested[0].expression} - {requested[1].expression}",
                          time_dimension_id=TIME_DIM_ID)]
    db = _db_for(revenue, _model())

    async def metadata(statement, *args, **kwargs):
        sql = str(statement)
        if "FROM measures" in sql:
            return _ScalarResult([_measure(name="Revenue"), _measure(name="Cost", measure_id=uuid.uuid4())])
        if "FROM dimensions" in sql:
            return _ScalarResult([_time_dim()])
        if "FROM kpis" in sql:
            return _ScalarResult(requested)
        return _ScalarResult([])

    db.execute = AsyncMock(side_effect=metadata)
    rows = [(date(2026, 10, 31), 10, 3), (date(2026, 11, 1), 100, 30)]
    reference_reads = []
    async with _seeded_schema(rows) as revenue_source, _seeded_schema(rows) as cost_source:
        async def router(model_id, query, bearer, **kwargs):
            if (dry_run := kpis._kpi_dry_run_sql.get()) is not None:
                dry_run.append(query)
                return {"rows": [{"value": 1}]}
            measure = "Revenue" if '"Revenue"' in query else "Cost"
            engine = revenue_source if common_source or measure == "Revenue" else cost_source
            day = "2026-10-31" if measure == "Revenue" else "2026-11-01"
            if common_source:
                day = "2026-10-31" if not reference_reads else "2026-11-01"
            if "__kpi_reference_day" in query:
                assert kwargs["force_route"] == "source"
                reference_reads.append(measure)
            sql = query.replace("CURRENT_DATE", f"DATE '{day}'").replace(
                '"acme_sales"', '"modelx"').replace('"business_date"', '"as_of_date"').replace(
                '"Revenue"', '"base_amount"').replace(
                '"Cost"', '"balance"' if common_source else '"base_amount"')
            async with engine.connect() as connection:
                result = await connection.execute(text(sql))
                return {"rows": [dict(row) for row in result.mappings()],
                        "executed_source_id": (revenue_source_id if engine is revenue_source else cost_source_id)}

        group = str(uuid.uuid4())

        async def request_scope():
            return ({"fact_group_id": group,
                     "_field_surface": {"model_id": str(TEST_MODEL_ID), "fact_group_id": group}}
                    if common_group else {})

        app.dependency_overrides[kpis.requested_query_scope] = request_scope
        try:
            with patch.object(kpis, "get_tenant_db", async_gen_from(db)), \
                 patch.object(kpis, "_execute_via_router", side_effect=router), \
                 patch.object(kpis, "probe_binds", AsyncMock(return_value=True)), \
                 patch.object(kpis, "probe_binds_batch", AsyncMock(
                     side_effect=lambda **kw: [True] * len(kw["statements"]))):
                response = await client.post(
                    f"{PREFIX}/evaluate-batch", params={"deployed_only": "false"},
                    json={"kpi_ids": [str(kpi.id) for kpi in requested]},
                )
        finally:
            app.dependency_overrides.pop(kpis.requested_query_scope, None)
    assert response.status_code == 200, response.text
    values = {item["kpi_id"]: item["value"] for item in response.json()["results"]}
    if nested:
        assert values == {str(requested[0].id): -7 if reverse_order else 7}
    elif common_source:
        assert values == {str(revenue.id): 10, str(cost.id): 3,
                          str(repeated.id): 3 if reverse_order else 10}
    else:
        assert values == {str(revenue.id): 10, str(cost.id): 100,
                          str(repeated.id): 100 if reverse_order else 10}
    assert len(reference_reads) == (1 if common_group else 2)


def _preview_rows(statement):
    """Keep preview data independent of authorization lookup order."""
    is_dimension_query = any(
        column.get("entity") is Dimension
        for column in getattr(statement, "column_descriptions", [])
    )
    return _ScalarResult([_time_dim()] if is_dimension_query else [])


@pytest.mark.asyncio
async def test_adhoc_ti_with_time_dimension_id_evaluates(client):
    """The wizard preview passes time_dimension (the dimension id) and the
    growth expression must evaluate against it."""
    model = _model()
    db = make_mock_db()
    db.get = get_by_class({Model: model, Dimension: _time_dim()})
    db.execute = AsyncMock(side_effect=_preview_rows)

    async def mock_execute(model_id, query, bearer, timeout_s=30.0, **kwargs):
        if reference := kpi_reference_date_result(query):
            return reference
        assert '"business_date"' in query
        if "- INTERVAL '1 month'" in query:
            return {"rows": [{"value": 200.0}]}
        return {"rows": [{"value": 260.0}]}

    with patch("src.api.kpis.get_tenant_db", async_gen_from(db)), \
         patch("src.api.kpis._execute_via_router", side_effect=mock_execute):
        resp = await client.post(
            f"{PREFIX}/evaluate-adhoc",
            json={
                "expression": 'pct_change(measure("Revenue"), "month")',
                "time_dimension": str(TIME_DIM_ID),
            },
        )
    assert resp.status_code == 200
    assert resp.json()["value"] == pytest.approx(0.30)


@pytest.mark.asyncio
async def test_adhoc_ti_without_time_dimension_400s_with_clear_message(client):
    model = _model()
    db = make_mock_db()
    db.get = AsyncMock(return_value=model)

    with patch("src.api.kpis.get_tenant_db", async_gen_from(db)), \
         patch("src.api.kpis._execute_via_router",
               AsyncMock(side_effect=AssertionError("must not execute SQL"))):
        resp = await client.post(
            f"{PREFIX}/evaluate-adhoc",
            json={"expression": 'pct_change(measure("Revenue"), "month")'},
        )
    assert resp.status_code == 400
    assert "time dimension" in resp.json()["detail"].lower()


# ---------------------------------------------------------------------------
# Derived-TI failure must fail loud with the precise cause — never fall
# through to the legacy window-over-aggregate SQL the router rejects.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_derived_ti_failure_fails_loud_with_cause(client):
    """A router failure inside the decomposed TI evaluation surfaces the
    real cause, not the generic 'check KPI expression and model scope'."""
    kpi = _kpi(
        expression='pct_change(measure("Revenue"), "month")',
        kpi_type="growth_rate",
        time_dimension_id=TIME_DIM_ID,
    )
    db = _db_for(kpi, _model())
    calls: list[str] = []

    async def mock_execute(model_id, query, bearer, timeout_s=30.0, **kwargs):
        calls.append(query)
        raise ValueError('relation "missing_table" does not exist')

    with patch("src.api.kpis.get_tenant_db", async_gen_from(db)), \
         patch("src.api.kpis._execute_via_router", side_effect=mock_execute):
        resp = await client.post(f"{PREFIX}/{kpi.id}/evaluate?deployed_only=false")
    assert resp.status_code == 200
    data = resp.json()
    assert data["value"] is None
    label = data["status_label"] or ""
    assert label.startswith("Time-intelligence evaluation failed — ")
    assert 'relation "missing_table" does not exist' in label
    # No fall-through: only the decomposed queries ran, never the legacy
    # window-over-aggregate SQL the router is known to reject.
    for q in calls:
        assert "OVER (" not in q.upper()


@pytest.mark.asyncio
async def test_adhoc_derived_ti_failure_400s_with_cause(client):
    """The wizard preview surfaces the precise decomposition failure."""
    model = _model()
    db = make_mock_db()
    db.get = get_by_class({Model: model, Dimension: _time_dim()})
    db.execute = AsyncMock(side_effect=_preview_rows)

    async def mock_execute(model_id, query, bearer, timeout_s=30.0, **kwargs):
        raise ValueError("permission denied for table fact_sales")

    with patch("src.api.kpis.get_tenant_db", async_gen_from(db)), \
         patch("src.api.kpis._execute_via_router", side_effect=mock_execute):
        resp = await client.post(
            f"{PREFIX}/evaluate-adhoc",
            json={
                "expression": 'pct_change(measure("Revenue"), "month")',
                "time_dimension": str(TIME_DIM_ID),
            },
        )
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert detail.startswith("Time-intelligence evaluation failed — ")
    assert "permission denied for table fact_sales" in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_middle", [False, True, "all_null"])
@pytest.mark.parametrize("authored_start", [None, "DATE '2026-05-01'", "DATE '2026-06-01'"])
@pytest.mark.parametrize("ti_type", ["moving_avg", "trailing_sum"])
@pytest.mark.parametrize("aggregation", ["sum", "count"])
async def test_moving_windows_use_fixed_calendar_periods_across_source_date_changes(missing_middle, authored_start, ti_type, aggregation):
    """Bugs12650/12953/12984: fixed periods preserve empty/NULL count semantics."""
    from datetime import date
    from decimal import Decimal
    from sqlalchemy import text
    from .integration.test_kpi_period_and_semi_additive_values_db import _DB_URL, _seeded_schema
    from src.api import kpis
    if not _DB_URL:
        pytest.skip("requires disposable PostgreSQL")
    rows = [(date(2026, 2, 1), 1000, 0), (date(2026, 3, 1), 10, 0),
            (date(2026, 5, 1), 7, 0), (date(2026, 5, 20), 23, 0),
            (date(2026, 6, 1), 4000, 0)]
    if not missing_middle:
        rows.append((date(2026, 4, 1), 20, 0))
        if aggregation == "count":
            rows.extend([(date(2026, 4, 2), 0, 0), (date(2026, 4, 3), 0, 0)])
    elif missing_middle == "all_null" and aggregation == "count":
        rows.append((date(2026, 4, 1), 0, None))
    physical_measure = "balance" if aggregation == "count" else "base_amount"
    async with _seeded_schema(rows) as engine:
        source_reads = 0

        async def router(model_id, query, bearer, **kwargs):
            nonlocal source_reads
            day = "2026-05-15" if source_reads == 0 else "2026-06-01"
            source_reads += 1
            sql = query.replace("CURRENT_DATE", f"DATE '{day}'").replace(
                '"acme_sales"', '"modelx"').replace('"business_date"', '"as_of_date"').replace(
                '"Revenue"', f'"{physical_measure}"')
            async with engine.connect() as connection:
                result = await connection.execute(text(sql))
                return {"rows": [dict(row) for row in result.mappings()]}

        with patch.object(kpis, "_execute_via_router", side_effect=router):
            value = await kpis._evaluate_ti_decomposed(
                'measure("Revenue")', TEST_MODEL_ID, "acme_sales", "token",
                {"Revenue": types.SimpleNamespace(default_agg=aggregation)},
                ti_type=ti_type, ti_grain="month", ti_n_periods=3,
                time_column="business_date", time_window_start_sql=authored_start,
            )
        # Independent period operands from the seeded rows. Present NULL-only
        # count is zero; an absent month supplies no operand.
        period_values = ([1, 0 if missing_middle == "all_null" else None if missing_middle else 3, 2]
                         if aggregation == "count" else [10, None if missing_middle else 20, 30])
        if authored_start == "DATE '2026-05-01'":
            period_values = period_values[-1:]
        elif authored_start:
            period_values = []
        operands = [Decimal(v) for v in period_values if v is not None]
        expected = (None if not operands else sum(operands) / len(operands)
                    if ti_type == "moving_avg" else sum(operands))
        assert value == expected


@pytest.mark.asyncio
async def test_value_and_target_measures_share_source_date_across_midnight(client):
    """A value and its target use the same period even when the source day advances."""
    from datetime import date
    from sqlalchemy import text
    from .integration.test_kpi_period_and_semi_additive_values_db import _DB_URL, _seeded_schema
    from .test_kpi_evaluate import _measure
    from src.api import kpis

    if not _DB_URL:
        pytest.skip("requires disposable PostgreSQL")
    model = _model()
    db = _db_for(_kpi(), model)

    async def metadata(statement, *args, **kwargs):
        if "FROM measures" in str(statement):
            return _ScalarResult([_measure(name="Revenue"), _measure(name="Cost")])
        if "FROM dimensions" in str(statement):
            return _ScalarResult([_time_dim()])
        return _ScalarResult([])

    db.execute = AsyncMock(side_effect=metadata)
    rows = [(date(2026, 4, 1), 10, 100), (date(2026, 5, 1), 30, 300),
            (date(2026, 6, 1), 1000, 3000)]
    async with _seeded_schema(rows) as engine:
        source_day = "2026-05-31"
        source_id = str(uuid.uuid4())

        async def router(model_id, query, bearer, **kwargs):
            nonlocal source_day
            sql = query.replace("CURRENT_DATE", f"DATE '{source_day}'").replace(
                '"acme_sales"', '"modelx"').replace('"business_date"', '"as_of_date"').replace(
                '"Revenue"', '"base_amount"').replace('"Cost"', '"balance"')
            async with engine.connect() as connection:
                result = await connection.execute(text(sql))
                answer = {
                    "rows": [dict(row) for row in result.mappings()],
                    "executed_source_id": source_id,
                }
            source_day = "2026-06-01"
            return answer

        with patch.object(kpis, "get_tenant_db", async_gen_from(db)), \
             patch.object(kpis, "_execute_via_router", side_effect=router):
            response = await client.post(f"{PREFIX}/evaluate-adhoc", json={
                "expression": 'moving_avg(measure("Revenue"), "month", literal(2))',
                "target_expression": 'moving_avg(measure("Cost"), "month", literal(2))',
                "time_dimension": str(TIME_DIM_ID),
            })
            assert response.status_code == 200, response.text
            assert response.json()["value"] == 20
            assert response.json()["target"] == 200
            # A separate evaluation captures its own source day.
            next_response = await client.post(f"{PREFIX}/evaluate-adhoc", json={
                "expression": 'moving_avg(measure("Revenue"), "month", literal(2))',
                "target_expression": 'moving_avg(measure("Cost"), "month", literal(2))',
                "time_dimension": str(TIME_DIM_ID),
            })
            assert next_response.status_code == 200, next_response.text
            assert next_response.json()["value"] == 515
            assert next_response.json()["target"] == 1650


@pytest.mark.asyncio
@pytest.mark.parametrize("persona_id", [None, str(uuid.uuid4())], ids=["unscoped", "selected-persona"])
@pytest.mark.parametrize("value_expression, saved_target, expected_value, expected_target, expected_status", [
    ('pct_change(measure("Revenue"), "quarter")', None, 0.5, 0.25, 1),
    ('pct_change(measure("Revenue"), "quarter")', 'prior_period(pct_change(measure("Revenue"), "quarter"), "quarter")', 0.5, 0.25, 1),
    ('pct_change(measure("Revenue"), "quarter")', 'prior_period(measure("Revenue"), "quarter")', 0.5, 1000.0, -1),
    ('moving_avg(measure("Revenue"), "quarter", literal(3))', None, 1100, 900, 1),
    ('(pct_change(measure("Revenue"), "quarter") + literal(0))', 'prior_period(pct_change(measure("Revenue"), "quarter"), "quarter")', 0.5, 0.25, 1),
])
async def test_saved_period_target_intent_reaches_target_evaluation(client, persona_id, value_expression, saved_target, expected_value, expected_target, expected_status):
    from datetime import date
    from sqlalchemy import text
    from shared.db.models import ModelVersion
    from shared.middleware.action_throttle import reset_action_quotas
    from .integration.test_kpi_period_and_semi_additive_values_db import _DB_URL, _seeded_schema, _pin_today
    from .conftest import bound_catalogue
    from src.api import kpis
    if not _DB_URL:
        pytest.skip("requires disposable PostgreSQL")
    reset_action_quotas()
    kpi = _kpi(expression=value_expression, kpi_type="moving_window" if value_expression.startswith("moving_avg") else "growth_rate", time_dimension_id=TIME_DIM_ID)
    kpi.target_type, kpi.target_period, kpi.target_expression = "prior_period", "quarter", saved_target
    model = _model()
    db = _db_for(kpi, model)
    from .test_kpi_evaluate import _measure
    async def metadata(statement, *args, **kwargs):
        sql = str(statement)
        if list(statement.selected_columns.keys()) == ["deployed_version_id", "deploy_epoch"]:
            return types.SimpleNamespace(one_or_none=lambda: (model.deployed_version_id, model.deploy_epoch))
        if "FROM measures" in sql:
            return _ScalarResult([_measure(name="Revenue")])
        if "FROM dimensions" in sql:
            return _ScalarResult([_time_dim()])
        if "FROM kpis" in sql:
            return _ScalarResult([kpi])
        return _ScalarResult([])
    db.execute = AsyncMock(side_effect=metadata)
    rows = [(date(2025, 10, 10), 800, 1), (date(2026, 1, 10), 1000, 1), (date(2026, 4, 10), 1500, 1)]
    if persona_id:
        # Other rows change prior growth from 25% to 800% if scope is lost.
        rows.append((date(2026, 1, 10), 6200, 0))
    persona = types.SimpleNamespace(id=uuid.UUID(persona_id)) if persona_id else None
    async with _seeded_schema(rows) as engine:
        async def router(model_id, query, bearer, **kwargs):
            surface = '"modelx"'
            if persona_id and kwargs.get("persona_id") == persona_id:
                surface = '(SELECT * FROM "modelx" WHERE "balance" = 1) AS "modelx"'
            sql = _pin_today(query).replace('"acme_sales"', surface).replace('"business_date"', '"as_of_date"').replace('"Revenue"', '"base_amount"')
            async with engine.connect() as connection:
                result = await connection.execute(text(sql))
                return {"rows": [dict(row) for row in result.mappings()]}
        with patch.object(kpis, "get_tenant_db", async_gen_from(db)), \
             patch.object(kpis, "_execute_via_router", side_effect=router), \
             patch.object(kpis, "resolve_effective_persona", AsyncMock(return_value=persona)), \
             patch.object(kpis, "_kpi_policy_fingerprint", AsyncMock(return_value="selected-policy")), \
             patch.object(kpis, "probe_binds", AsyncMock(return_value=True)), \
             patch.object(kpis, "probe_binds_batch", AsyncMock(side_effect=lambda **kw: [True] * len(kw["statements"]))):
            context = await kpis._build_evaluation_context(kpi, db, TEST_MODEL_ID, model=model)
            from src.kpi_evaluator import MeasureValueProvider, evaluate_kpi
            hook = kpis._build_ti_evaluator(TEST_MODEL_ID, model.slug, "token", {}, time_column="business_date", persona_id=persona_id)
            result = await evaluate_kpi(context, MeasureValueProvider(evaluate_time_intelligence=hook))
            assert result.error is None
            assert result.value == expected_value
            assert result.target == expected_target
            assert result.status == expected_status
            params = {"persona_id": persona_id} if persona_id else {}
            draft_params = {"deployed_only": "false", **params}
            single = await client.post(f"{PREFIX}/{kpi.id}/evaluate", params=draft_params)
            kpis.get_kpi_cache().clear()
            batch = await client.post(f"{PREFIX}/evaluate-batch", params=draft_params, json={"kpi_ids": [str(kpi.id)]})
            preview_request = {
                "expression": kpi.expression,
                "target_expression": context.target_expression,
                "time_dimension": str(TIME_DIM_ID),
            }
            if persona_id:
                dimensions = [{"id": str(TIME_DIM_ID), "name": "business_date", "is_time_dim": True}]
                draft_get = db.get.side_effect
                async def published_get(cls, obj_id):
                    if cls is ModelVersion and obj_id == model.deployed_version_id:
                        return types.SimpleNamespace(model_id=model.id, snapshot_json={"kpis": [], "dimensions": dimensions})
                    return await draft_get(cls, obj_id)
                with bound_catalogue("dimensions", dimensions, [TIME_DIM_ID], persona_id=persona_id) as surface:
                    model.deployed_version_id = uuid.UUID(surface.return_value["deployed_version_id"])
                    model.deploy_epoch = 1
                    db.get.side_effect = published_get
                    preview = await client.post(f"{PREFIX}/evaluate-adhoc", params=params, json=preview_request)
            else:
                preview = await client.post(f"{PREFIX}/evaluate-adhoc", json=preview_request)
            assert single.status_code == batch.status_code == preview.status_code == 200, preview.text
            for item in (single.json(), batch.json()["results"][0], preview.json()):
                assert item["value"] == expected_value
                assert item["target"] == expected_target
                assert item["status"] == expected_status


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_target, expected_target, expected_status", [
    (None, 100, 1),
    ('prior_period(measure("Revenue"), "quarter")', 1000, -1),
])
async def test_reopened_prior_target_follows_formula_edits_only_when_implicit(saved_target, expected_target, expected_status):
    from datetime import date
    from sqlalchemy import text
    from .integration.test_kpi_period_and_semi_additive_values_db import _DB_URL, _seeded_schema, _pin_today
    from src.api import kpis
    from src.kpi_evaluator import MeasureValueProvider, evaluate_kpi
    if not _DB_URL:
        pytest.skip("requires disposable PostgreSQL")
    kpi = _kpi(expression='measure("Revenue")')
    kpi.target_type, kpi.target_period, kpi.target_expression = "prior_period", "quarter", saved_target
    rows = [(date(2026, 1, 10), 1000, 100), (date(2026, 4, 10), 1500, 120)]
    async with _seeded_schema(rows) as engine:
        async def router(model_id, query, bearer, **kwargs):
            sql = _pin_today(query).replace('"acme_sales"', '"modelx"').replace('"business_date"', '"as_of_date"').replace('"Revenue"', '"base_amount"').replace('"Cost"', '"balance"')
            async with engine.connect() as connection:
                result = await connection.execute(text(sql))
                return {"rows": [dict(row) for row in result.mappings()]}
        async def current_value(name):
            response = await router(TEST_MODEL_ID, f'SELECT SUM("{name}") FROM "acme_sales" WHERE "business_date" >= DATE_TRUNC(\'quarter\', CURRENT_DATE)', "token")
            return next(iter(response["rows"][0].values()))
        with patch.object(kpis, "_execute_via_router", side_effect=router):
            provider = MeasureValueProvider(get_measure_value=current_value, evaluate_time_intelligence=kpis._build_ti_evaluator(TEST_MODEL_ID, "acme_sales", "token", {}, time_column="business_date"))
            before = await evaluate_kpi(await kpis._build_evaluation_context(kpi, None, TEST_MODEL_ID), provider)
            assert (before.value, before.target, before.status) == (1500, 1000, 1)
            kpi.expression = 'measure("Cost")'
            after = await evaluate_kpi(await kpis._build_evaluation_context(kpi, None, TEST_MODEL_ID), provider)
            assert after.error is None
            assert (after.value, after.target, after.status) == (120, expected_target, expected_status)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["budget", "source", "invalid_reference_date", "no_data"])
@pytest.mark.parametrize("location", ["value", "target"])
async def test_nested_time_intelligence_failure_cannot_serve_coalesce_fallback(client, failure, location):
    """Bug-12983: value/target failures stay distinct from genuine no-data."""
    from decimal import Decimal
    expression = 'coalesce(moving_avg(measure("M"), literal(50), "month"), kpi("A"))'
    kpi = _kpi(expression=expression if location == "value" else 'kpi("A")', time_dimension_id=TIME_DIM_ID)
    if location == "target":
        kpi.target_type, kpi.target_expression = "expression", expression
    db = _db_for(kpi, _model())
    operand = _kpi(expression="literal(1)")
    operand.name = "A"
    original_execute = db.execute

    async def load_definitions(stmt, *args, **kwargs):
        if "kpis.name IN" in str(stmt):
            return _ScalarResult([operand])
        return await original_execute(stmt, *args, **kwargs)

    db.execute = AsyncMock(side_effect=load_definitions)
    requests = []

    async def router(model_id, query, bearer, **kwargs):
        if query.startswith("SELECT 1 AS value"):
            return {"rows": [{"value": 1}]}
        if reference := kpi_reference_date_result(query):
            if failure == "source":
                raise ValueError("reference source unavailable")
            if failure == "invalid_reference_date":
                return {"rows": [{"__kpi_reference_day": None}]}
            return reference
        requests.append(query)
        if failure == "no_data":
            return {"rows": [{"value": None}]}
        return {"rows": [{"value": Decimal("9" * 310)}]}

    with patch("src.api.kpis.get_tenant_db", async_gen_from(db)), \
         patch("src.api.kpis._execute_via_router", side_effect=router):
        response = await client.post(f"{PREFIX}/{kpi.id}/evaluate?deployed_only=false")
    assert response.status_code == 200
    result = response.json()
    assert len([sql for sql in requests if 'WHERE "business_date"' in sql]) == (50 if failure in ("budget", "no_data") else 0)
    assert result["evaluation_path"] == "python"
    if failure == "no_data":
        assert result["value"] == 1
        if location == "target":
            assert result["target"] == 1
        assert not (result["status_label"] or "").startswith("Evaluation failed")
        return
    assert result["value"] == (None if location == "value" else 1)
    assert result["target"] is None and result["evaluation_failed"]
    assert result["status_label"].startswith("Evaluation failed")
    cause = {"budget": "budget", "source": "reference source unavailable",
             "invalid_reference_date": "valid KPI reference date"}[failure]
    assert cause in result["status_label"]
