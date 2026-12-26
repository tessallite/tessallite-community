"""Only the governed source path calculates time comparisons."""
from __future__ import annotations

import types
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from conftest import make_routing_session

from src.ir.logical_query import BoundQuery, LogicalQuery, SelectExpression
from src.rewrite.aggregate import rewrite_for_aggregate
from src.routing.aggregate_matcher import AggregateSkipReason, find_best_aggregate


pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _agg(*, grain, grain_physical_cols, columns, table="agg_sales", schema="acme_agg"):
    return types.SimpleNamespace(
        id="agg-1", physical_table_name=table, target_schema=schema,
        grain=list(grain), grain_physical_cols=list(grain_physical_cols),
        columns=list(columns), status="fresh", is_stale=False,
        last_refreshed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        built_for_version_id=None, built_for_epoch=None,
        refresh_policy=None,
    )


def _agg_col(measure_name, stat_type, physical_col_name):
    return types.SimpleNamespace(
        measure=types.SimpleNamespace(name=measure_name),
        stat_type=stat_type, physical_col_name=physical_col_name,
    )


def _se_var(name, alias=None, agg="sum"):
    """SELECT expression for a variant measure (analytical: AGG("name"))."""
    return SelectExpression(
        raw_text=f'{agg.upper()}("{name}")', alias=alias,
        classification="analytical", agg_function=agg,
        inner_column=name, inner_literal=None,
    )


def _se_dim(name, alias=None):
    """SELECT expression for a bare dimension reference."""
    return SelectExpression(
        raw_text=f'"{name}"', alias=alias, classification="passthrough",
        agg_function=None, inner_column=name, inner_literal=None,
    )


def _bound(*, resolved_measures, resolved_dimensions, grain, time_period_grains=None,
           dim_types=None, filters=None, select_expressions=None,
           deployed_version_id=None, order_by=None, limit=None, offset=None,
           having_raw=None):
    model = types.SimpleNamespace(
        id="m-1", slug="testmodel",
        deployed_version_id=deployed_version_id, deploy_epoch=0,
    )
    lq = LogicalQuery(
        model_id="m-1", protocol="jdbc", raw_query="SELECT ...",
        requested_measures=[m.name for m in resolved_measures],
        requested_dimensions=[d.name for d in resolved_dimensions],
        filters=[], grain=list(grain), order_by=list(order_by or []),
        limit=limit, offset=offset, query_fingerprint="pv-test",
        select_expressions=select_expressions or [],
        time_period_grains=time_period_grains, having_raw=having_raw,
    )
    return BoundQuery(
        logical_query=lq, model=model,
        resolved_measures=list(resolved_measures),
        resolved_dimensions=list(resolved_dimensions),
        resolved_filters=list(filters or []),
        resolved_dimensions_by_name={d.name: d for d in resolved_dimensions},
        dim_type_by_name=dict(dim_types or {}),
    )


def _figure(name, kind):
    return types.SimpleNamespace(
        name=name, variant_kind=kind, variant_of_measure_id=None,
        date_dimension_column_id="dcol", date_dimension_uda_id=None,
    )


def _region_dim():
    return types.SimpleNamespace(
        id="dim-region", name="region", is_time_dim=False,
        dimension_kind="attribute", data_type="text",
    )


def _month_dim(name="sale_month"):
    return types.SimpleNamespace(
        id=f"dim-{name}", name=name, is_time_dim=True, dimension_kind="time",
        time_grain="month", hierarchy_id=None, source_column_id="dcol",
        data_type="date",
    )


# ---------------------------------------------------------------------------
# Envelope integration — the variant is one GROUP-BY query through the ordinary path
# ---------------------------------------------------------------------------

class TestEnvelopeIntegration:
    def _scenario(self, **bound_over):
        agg = _agg(
            grain=["region", "product", "sale_month"],
            grain_physical_cols=["region_c", "product_c", "month_c"],
            columns=[_agg_col("Sales", "sum", "sales__sum")],
        )
        base = dict(
            resolved_measures=[_figure("YTD Sales", "ytd")],
            resolved_dimensions=[_region_dim(), _month_dim()],
            grain=["region", "sale_month"],
            dim_types={"sale_month": "date", "region": "text"},
            select_expressions=[
                _se_dim("region"), _se_dim("sale_month"),
                _se_var("YTD Sales", "ytd"),
            ],
        )
        base.update(bound_over)
        return _bound(**base), agg

    @pytest.mark.parametrize("kind", ["ytd", "prior_year", "lag", "trailing_n", "pct_change", "cagr"])
    async def test_no_aggregate_answers_a_time_comparison(self, kind):
        """Bug-13641, Bug-11016: never read stored values for a time comparison."""
        from src.rewrite.aggregate import AggregateRewriteUnsupported

        bound, agg = self._scenario(
            resolved_measures=[_figure("YTD Sales", kind)],
        )
        agg.columns.append(_agg_col("YTD Sales", "sum", "ytd_sales__stored"))
        with patch("src.routing.aggregate_matcher.load_active_aggregates", AsyncMock(return_value=[agg])):
            decision = await find_best_aggregate(bound, make_routing_session())
        assert decision.aggregate is None
        assert decision.skip_reasons == [AggregateSkipReason.PERIOD_VARIANT_UNPROVEN]
        with pytest.raises(AggregateRewriteUnsupported, match="time comparison"):
            rewrite_for_aggregate(bound, agg, "postgres")

    @pytest.mark.parametrize("named_in", ["having", "order", "order_expression", "measure_filter"])
    async def test_a_time_comparison_tested_or_sorted_and_not_shown_is_declined_too(self, named_in):
        """A report that only filters on or sorts by a time comparison still
        needs it calculated from hierarchy members. The aggregate and the
        pocket rewrite decline; the router serves the source route. A plain
        measure named the same way is not declined by this rule."""
        from src.ir.logical_query import BoundMeasurePredicate
        from src.rewrite.aggregate import AggregateRewriteUnsupported
        from src.rewrite.pocket import PocketRewriteUnsupported, rewrite_for_pocket
        from src.rewrite.variant_date import statement_time_comparisons

        sales = types.SimpleNamespace(
            name="Sales", variant_kind=None, variant_of_measure_id=None,
            measure_type="standard", default_agg="sum", semi_additive_behavior=None,
        )
        other = types.SimpleNamespace(
            name="Cost", variant_kind=None, variant_of_measure_id=None,
            measure_type="standard", default_agg="sum", semi_additive_behavior=None,
        )
        figure = _figure("YTD Sales", "ytd")

        def scenario(name, measure):
            bound, agg = self._scenario(
                resolved_measures=[sales],
                select_expressions=[_se_dim("region"), _se_dim("sale_month"), _se_var("Sales")],
            )
            bound.deployed_shape = types.SimpleNamespace(measures=[sales, other, figure])
            logical = bound.logical_query
            if named_in == "having":
                logical.having_raw = f'HAVING SUM("{name}") > 1'
                logical.having_columns = [name]
            elif named_in == "order":
                logical.order_by = [(name, "desc")]
            elif named_in == "order_expression":
                logical.raw_query = (
                    'SELECT region, sale_month, SUM("Sales") FROM testmodel '
                    f'GROUP BY region, sale_month ORDER BY SUM("{name}") DESC'
                )
                logical.has_unresolvable_order = True
            else:
                bound.resolved_measure_filters = [BoundMeasurePredicate(
                    measure_id="x", measure_name=name, operator="gt", value=1,
                    effective_aggregation="sum", measure=measure,
                )]
            return bound, agg

        bound, agg = scenario("YTD Sales", figure)
        assert statement_time_comparisons(bound) == ["YTD Sales"]
        with patch("src.routing.aggregate_matcher.load_active_aggregates", AsyncMock(return_value=[agg])):
            decision = await find_best_aggregate(bound, make_routing_session())
        assert decision.aggregate is None
        assert decision.skip_reasons == [AggregateSkipReason.PERIOD_VARIANT_UNPROVEN]
        with pytest.raises(AggregateRewriteUnsupported, match="time comparison"):
            rewrite_for_aggregate(bound, agg, "postgres")
        pocket = types.SimpleNamespace(id="p1", physical_table_name="pk", target_schema=None)
        with pytest.raises(PocketRewriteUnsupported, match="calculated by the model"):
            rewrite_for_pocket(bound, pocket, "postgres")

        plain, _ = scenario("Cost", other)
        assert statement_time_comparisons(plain) == []
