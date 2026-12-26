"""A BI table load that names a time-variant measure must not be rejected.

Live symptom (Power BI, JDBC gateway, model ``modely``, 2026-09-23): the table
load selects every catalogue column by name with no GROUP BY::

    select "$Ordered"."channel_name", ..., "$Ordered"."base_amount_ytd", ...
    from "project1"."modely" "$Ordered" order by "$Ordered"."date_key" limit 4096

The gateway classifies it as an ungrouped detail-row query (force_route=raw).
Plain measures bind as per-row values, but a time-variant or calculated
measure has no per-row value and stays a resolved measure, so the router's
SELECT-vs-GROUP-BY check rejected the whole load with 42601 ("Dimension ...
appears in SELECT but not in GROUP BY") for every column. ``SELECT *`` of the
same model worked, because the raw route renders those measures as typed
NULLs. The explicit projection must be served the same way.

The SELECT-vs-GROUP-BY refusal is one rule for every caller: a user with an
active row-security rule gets the same raw route or the same refusal as a user
without one, whatever route the request pins (Bug-13647). Deciding it early
keeps the model diagnostics and any Model Health alert. When aggregations
are switched off, the router still reports a detail load rendered by the raw
route as raw.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from shared.semantic.model_alerts import CATEGORY_QUERY_FALLBACK, OBJECT_MEASURE
from src.rewrite.raw_sql import RawRouteUnsupported
from src.routing.aggregate_matcher import AggregateSkipReason
from src.routing.router import route_query
from src.security import CompiledPredicate

from conftest import make_dimension, make_measure
from test_query_flow import _bind
from test_row_security_routing import _db_returning

_PATCH_LOAD = "src.routing.aggregate_matcher.load_active_aggregates"
_PATCH_RAW_REWRITE = "src.routing.router.rewrite_for_raw"
_PATCH_SOURCE_REWRITE = "src.routing.router.rewrite_for_source"
_PATCH_RECORD_ALERT = "shared.semantic.model_alerts.record_alert"

pytestmark = pytest.mark.integration

_SQL = "SELECT region_code, revenue_ytd FROM sales"

_NORTH_ONLY = CompiledPredicate(
    sql_expression="\"region_code\" = 'NORTH'",
    active_rule_ids=("r1",),
    security_dimension_columns=("region_code",),
    compile_connector="postgresql",
)


def _variant_query():
    ytd = make_measure("revenue_ytd", variant_kind="ytd")
    return _bind(_SQL, [ytd], [make_dimension("region_code")])


@pytest.mark.parametrize("row_security", [None, _NORTH_ONLY], ids=["open", "secured"])
async def test_raw_flagged_detail_load_with_variant_measure_is_served_raw(row_security):
    bq = _variant_query()
    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load, \
            patch(_PATCH_RAW_REWRITE, new_callable=AsyncMock) as mock_raw:
        mock_raw.return_value = (
            'SELECT "region_code", CAST(NULL AS numeric) AS "revenue_ytd" FROM fact_sales'
        )
        decision = await route_query(
            bq, _db_returning([]), force_route="raw", row_security=row_security,
        )

    assert decision.route_type == "raw"
    assert decision.aggregate_id is None
    mock_raw.assert_called_once()
    # Detail rows are never served from an aggregate (cardinality collapse).
    mock_load.assert_not_called()
    if row_security is not None:
        assert "\"region_code\" = 'NORTH'" in decision.rewritten_query


@pytest.mark.parametrize("protocol", ["jdbc", "rest", "mcp", "agent", "mdx", "dax"])
async def test_ungrouped_detail_query_is_inferred_by_the_router(protocol):
    bq = _variant_query()
    bq.logical_query.protocol = protocol
    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load, \
            patch(_PATCH_RAW_REWRITE, new_callable=AsyncMock) as mock_raw:
        mock_raw.return_value = "SELECT region_code, NULL AS revenue_ytd FROM source"
        decision = await route_query(bq, _db_returning([]))
    assert decision.route_type == "raw"
    mock_raw.assert_awaited_once()
    mock_load.assert_not_called()


@pytest.mark.parametrize("row_security", [None, _NORTH_ONLY], ids=["open", "secured"])
async def test_raw_builder_refusal_keeps_the_original_rejection(row_security):
    bq = _variant_query()
    with patch(_PATCH_LOAD, new_callable=AsyncMock), \
            patch(_PATCH_RAW_REWRITE, new_callable=AsyncMock) as mock_raw:
        mock_raw.side_effect = RawRouteUnsupported("not representable")
        with pytest.raises(HTTPException) as exc:
            await route_query(
                bq, _db_returning([]), force_route="raw", row_security=row_security,
            )
    assert exc.value.status_code == 422
    assert "appears in SELECT but not in GROUP BY" in exc.value.detail


@pytest.mark.parametrize("force_route", ["source", "aggregate"])
@pytest.mark.parametrize("row_security", [None, _NORTH_ONLY], ids=["open", "secured"])
async def test_ungrouped_dimension_is_refused_on_every_other_route(row_security, force_route):
    """Without the raw route the same question gets the same refusal, before
    any rewrite, whether or not the caller's rows are restricted."""
    bq = _variant_query()
    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load, \
            patch(_PATCH_RAW_REWRITE, new_callable=AsyncMock) as mock_raw:
        with pytest.raises(HTTPException) as exc:
            await route_query(
                bq, _db_returning([]), force_route=force_route, row_security=row_security,
            )
    assert exc.value.status_code == 422
    assert "Dimension 'region_code' appears in SELECT but not in GROUP BY" in exc.value.detail
    mock_raw.assert_not_called()
    mock_load.assert_not_called()


_RAW_SQL = 'SELECT "region_code", CAST(NULL AS numeric) AS "revenue_ytd" FROM fact_sales'


def _disable_model(bq):
    bq.model.status = "disabled"


def _disable_aggregations(bq):
    bq.model.aggregations_enabled = False


def _invalidate_measure(bq):
    bq.uses_invalid_objects = [("measure", "revenue_ytd")]


_SOURCE_ONLY_STATES = {
    "model-disabled": (_disable_model, "Model is disabled",
                       [AggregateSkipReason.MODEL_DISABLED]),
    "aggregations-disabled": (_disable_aggregations, "Aggregations are disabled",
                              [AggregateSkipReason.AGGREGATIONS_DISABLED]),
    "invalid-object": (_invalidate_measure, "invalid semantic objects",
                       [AggregateSkipReason.INVALID_SEMANTIC_OBJECTS]),
}


@pytest.mark.parametrize("state", list(_SOURCE_ONLY_STATES))
async def test_detail_load_reports_its_route_and_model_state(state):
    """The detail load is rendered as typed NULLs, never as a grouped source
    query, while preserving model diagnostics and alerts."""
    apply_state, reason, skip_reasons = _SOURCE_ONLY_STATES[state]
    bq = _variant_query()
    apply_state(bq)
    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load, \
            patch(_PATCH_RAW_REWRITE, new_callable=AsyncMock) as mock_raw, \
            patch(_PATCH_SOURCE_REWRITE, new_callable=AsyncMock) as mock_source, \
            patch(_PATCH_RECORD_ALERT, new_callable=AsyncMock) as mock_alert:
        mock_raw.return_value = _RAW_SQL
        decision = await route_query(bq, _db_returning([]), force_route="raw")

    assert decision.route_type == ("raw" if state == "aggregations-disabled" else "source")
    assert reason in decision.reason
    assert decision.aggregate_skipped_reasons == skip_reasons
    assert decision.rewritten_query == _RAW_SQL
    mock_source.assert_not_called()
    mock_load.assert_not_called()
    if state == "invalid-object":
        mock_alert.assert_awaited_once()
        alert = mock_alert.await_args.kwargs
        assert alert["category"] == CATEGORY_QUERY_FALLBACK
        assert alert["related_object_type"] == OBJECT_MEASURE
        assert alert["related_object_id"] == "m-revenue_ytd"
    else:
        mock_alert.assert_not_called()


@pytest.mark.parametrize("state", list(_SOURCE_ONLY_STATES))
async def test_source_only_model_state_refuses_a_detail_load_raw_cannot_render(state):
    apply_state, _reason, _skip = _SOURCE_ONLY_STATES[state]
    bq = _variant_query()
    apply_state(bq)
    with patch(_PATCH_LOAD, new_callable=AsyncMock), \
            patch(_PATCH_RAW_REWRITE, new_callable=AsyncMock) as mock_raw, \
            patch(_PATCH_SOURCE_REWRITE, new_callable=AsyncMock) as mock_source, \
            patch(_PATCH_RECORD_ALERT, new_callable=AsyncMock):
        mock_raw.side_effect = RawRouteUnsupported("not representable")
        with pytest.raises(HTTPException) as exc:
            await route_query(bq, _db_returning([]), force_route="raw")
    assert exc.value.status_code == 422
    assert "Dimension 'region_code' appears in SELECT but not in GROUP BY" in exc.value.detail
    mock_source.assert_not_called()


def test_raw_projection_keeps_the_requested_column_order():
    """The gateway describes columns in SELECT-list order; the raw builder
    emits dimensions before measures, so a catalogue-ordered load that puts a
    variant measure between plain columns must be reordered back."""
    from src.rewrite.raw_sql import _in_requested_order

    bq = _bind(
        "SELECT region_code, revenue_ytd, channel FROM sales",
        [make_measure("revenue_ytd", variant_kind="ytd")],
        [make_dimension("region_code"), make_dimension("channel")],
    )
    built = [
        '"f"."region_code" AS "region_code"',
        '"f"."channel" AS "channel"',
        'CAST(NULL AS NUMERIC) AS "revenue_ytd"',
    ]
    assert _in_requested_order(built, bq) == [built[0], built[2], built[1]]
    # A mismatch between requested and built names leaves the order alone.
    assert _in_requested_order(built[:2], bq) == built[:2]


def _route_for_sql(sql, table_columns=None, spellings=None):
    """Bind each measure column to its spelling, as the binder records it."""
    from types import SimpleNamespace
    from src.routing.router import _effective_force_route
    measures = [SimpleNamespace(id=f"m-{column['name']}", name=column["name"])
                for columns in (table_columns or {}).values() for column in columns
                if column.get("kind") == "measure"]
    bound = SimpleNamespace(
        logical_query=SimpleNamespace(protocol="jdbc", raw_query=sql, input_dialect="postgres"),
        resolved_measures=measures,
        bare_measure_inputs={
            (spellings or {}).get(measure.name, measure.name): measure for measure in measures
        },
    )
    return _effective_force_route(bound)


class TestClassifyUngroupedQuery:

    def test_ungrouped_with_dimension_returns_raw(self):
        sql = 'SELECT "region_code", "amount" FROM "project1"."modelx"'
        assert _route_for_sql(sql) == "raw"

    def test_grouped_returns_none(self):
        sql = (
            'SELECT "region_code", SUM("amount") '
            'FROM "project1"."modelx" GROUP BY "region_code"'
        )
        assert _route_for_sql(sql) is None

    def test_aggregate_only_returns_source(self):
        sql = 'SELECT COUNT(*) FROM "project1"."modelx"'
        assert _route_for_sql(sql) is None

    def test_aggregate_only_sum_returns_source(self):
        sql = 'SELECT SUM("amount"), AVG("price") FROM "project1"."modelx"'
        assert _route_for_sql(sql) is None

    def test_select_star_returns_raw(self):
        sql = 'SELECT * FROM "project1"."modelx"'
        assert _route_for_sql(sql) == "raw"

    def test_mixed_agg_and_dimension_returns_none(self):
        # Bug-5879: an explicit aggregate function mixed with a plain column
        # is an aggregation request — it uses the grouping validation (normal
        # flow), not the raw route, which strips aggregation wrappers and
        # would silently return per-row values for SUM("amount").
        sql = (
            'SELECT "region_code", SUM("amount") '
            'FROM "project1"."modelx"'
        )
        assert _route_for_sql(sql) is None

    def test_mixed_measure_column_and_dimension_returns_raw(self):
        # A flat measure COLUMN (no aggregate function) next to a dimension
        # is a detail-row browse — stays on the raw route.
        sql = (
            'SELECT "region_code", "amount" '
            'FROM "project1"."modelx"'
        )
        table_columns = {
            "modelx": [
                {"name": "region_code", "kind": "dimension"},
                {"name": "amount", "kind": "measure"},
            ]
        }
        assert _route_for_sql(sql, table_columns) == "raw"

    def test_window_function_returns_none(self):
        # Bug-5879: the raw builder cannot render window functions.
        sql = (
            'SELECT "region_code", ROW_NUMBER() OVER (ORDER BY "amount") '
            'FROM "project1"."modelx"'
        )
        assert _route_for_sql(sql) is None

    def test_scalar_subquery_returns_none(self):
        # Bug-5879: the raw builder cannot render subqueries.
        sql = (
            'SELECT "region_code", (SELECT MAX("amount") FROM "project1"."modelx") '
            'FROM "project1"."modelx"'
        )
        assert _route_for_sql(sql) is None

    def test_exists_subquery_returns_none(self):
        # Bug-5879: correlated EXISTS predicates cannot be represented on
        # the raw route even when the SELECT list is plain columns.
        sql = (
            'SELECT "region_code" FROM "project1"."modelx" m1 '
            'WHERE EXISTS (SELECT 1 FROM "project1"."modelx" m2 '
            'WHERE m2."region_code" = m1."region_code")'
        )
        assert _route_for_sql(sql) is None

    def test_distinct_returns_none(self):
        # Bug-5879: the raw builder does not emit DISTINCT.
        sql = 'SELECT DISTINCT "region_code" FROM "project1"."modelx"'
        assert _route_for_sql(sql) is None

    def test_expression_over_aggregates_returns_none(self):
        # Bug-5879: COALESCE/arithmetic over aggregates is aggregate-shaped;
        # the raw route cannot render it.
        sql = (
            'SELECT COALESCE(SUM("amount"), 0) '
            'FROM "project1"."modelx"'
        )
        assert _route_for_sql(sql) is None

    def test_empty_sql_returns_none(self):
        assert _route_for_sql("") is None

    def test_non_select_returns_none(self):
        sql = 'SET application_name = "power_bi"'
        assert _route_for_sql(sql) is None

    def test_no_table_returns_none(self):
        sql = "SELECT 1"
        assert _route_for_sql(sql) is None

    def test_known_measure_column_treated_as_aggregate(self):
        table_columns = {
            "modelx": [
                {"name": "amount", "kind": "measure"},
                {"name": "region_code", "kind": "dimension"},
            ]
        }
        sql = 'SELECT "amount" FROM "modelx"'
        assert _route_for_sql(sql, table_columns) is None

    def test_known_measure_with_dimension_returns_raw(self):
        table_columns = {
            "modelx": [
                {"name": "amount", "kind": "measure"},
                {"name": "region_code", "kind": "dimension"},
            ]
        }
        sql = 'SELECT "region_code", "amount" FROM "modelx"'
        assert _route_for_sql(sql, table_columns) == "raw"

    def test_min_max_aggregate_returns_source(self):
        sql = 'SELECT MIN("price"), MAX("price") FROM "project1"."modelx"'
        assert _route_for_sql(sql) is None

    def test_top_n_without_group_by_returns_raw(self):
        sql = (
            'SELECT "region_code", "amount" '
            'FROM "project1"."modelx" LIMIT 100'
        )
        assert _route_for_sql(sql) == "raw"

    def test_where_clause_no_group_by_returns_raw(self):
        sql = (
            'SELECT "region_code", "amount" '
            'FROM "project1"."modelx" '
            'WHERE "region_code" = \'NORTH\''
        )
        assert _route_for_sql(sql) == "raw"

    def test_measure_role_follows_the_bound_spelling_not_the_measure_name(self):
        table_columns = {"modelx": [{"name": "Amount", "kind": "measure"}]}
        # The binder bound the source column name ``amt`` to the measure.
        sql = 'SELECT "amt" FROM "modelx"'
        assert _route_for_sql(sql, table_columns, spellings={"Amount": "amt"}) is None
        # A column that only shares the measure's name bound to something else.
        sql = 'SELECT "Amount" FROM "modelx"'
        assert _route_for_sql(sql, table_columns, spellings={"Amount": "amt"}) == "raw"
