"""A dbt metric filter scopes only its own metric.

The importer carries a filtered simple metric as its own measure over a computed
attribute ``CASE WHEN <condition> THEN <value> END`` on the semantic model's
table, keeping the base aggregation. It never writes the filter to a persona,
whose filters scope every measure. A filter it cannot translate is named, and no
measure is created for it.
"""
from __future__ import annotations

import textwrap

import pytest
from sqlglot import exp, parse_one
from sqlglot.executor import execute

from shared.db.models import ModelColumn, ModelTable
from shared.importers.dbt_mapper import map_dbt_to_tessallite
from shared.importers.dbt_parser import DbtParseError, parse_dbt_yaml
from shared.semantic.uda_validation import ProposedAttribute, validate_uda_expression

_ORDERS = """\
semantic_models:
  - name: orders
    model: ref('orders')
    entities:
      - name: order
        type: primary
        expr: order_id
      - name: customer
        type: foreign
        expr: customer_id
    dimensions:
      - name: status
        type: categorical
      - name: channel
        type: categorical
        expr: sales_channel
    measures:
      - name: revenue
        agg: sum
        expr: amount
      - name: completed_orders_flag
        agg: sum_boolean
        expr: is_complete
"""


def _map(metrics: str):
    parsed = parse_dbt_yaml(_ORDERS + textwrap.dedent(metrics))
    result = map_dbt_to_tessallite(parsed)
    return result.bundle["models"][0], result.warnings


def _attribute(snapshot: dict, measure: dict) -> dict:
    return next(
        u for u in snapshot["user_defined_attributes"]
        if u["id"] == measure["user_defined_attribute_id"]
    )


def test_filtered_metric_becomes_a_measure_over_its_condition():
    """Bug-14650: the metric's rows are the rows its filter admits; the base measure and personas are unchanged."""
    snapshot, warnings = _map("""\
        metrics:
          - name: completed_revenue
            type: simple
            label: Completed Revenue
            type_params:
              measure:
                name: revenue
                filter: "{{ Dimension('channel') }} <> 'test'"
            filter: "{{ Dimension('order__status') }} = 'completed' AND region_code = 'EU'"
    """)
    measures = {m["name"]: m for m in snapshot["measures"]}
    base, filtered = measures["revenue"], measures["completed_revenue"]

    assert base["display_name"] != "Completed Revenue"
    assert base["source_column_id"] is not None
    assert filtered["measure_type"] == "standard"
    assert filtered["default_agg"] == "sum"
    assert filtered["display_name"] == "Completed Revenue"
    assert filtered["source_column_id"] is None
    assert not filtered["is_invalid"]
    attribute = _attribute(snapshot, filtered)
    assert attribute["expression"] == (
        """CASE WHEN ("status" = 'completed' AND region_code = 'EU') """
        """AND ("sales_channel" <> 'test') THEN "amount" END"""
    )
    assert attribute["table_id"] == snapshot["tables"][0]["id"]
    assert attribute["output_data_type"] == "numeric"
    assert attribute["validated"] is False
    table = ModelTable(**snapshot["tables"][0])
    columns = {c["column_name"]: ModelColumn(**c) for c in snapshot["columns"]}
    assert "region_code" not in {d["name"] for d in snapshot["dimensions"]}
    validation = validate_uda_expression(
        ProposedAttribute(attribute["id"], table.id, attribute["expression"]),
        table=table, siblings=[], columns_by_name=columns,
    )
    assert set(validation.referenced_columns) == {"status", "region_code", "sales_channel", "amount"}
    assert all(not p.get("default_filters") for p in snapshot["personas"])
    imported = [w for w in warnings if w.code == "dbt.metric_filter_imported"]
    assert [w.element for w in imported] == ["completed_revenue"]


@pytest.mark.parametrize(("measure", "column"), [("revenue", "amount"), ("gross-amount", "gross-amount")])
def test_filtered_sum_uses_registered_columns(measure, column):
    source = _ORDERS.replace("name: status", 'name: "true"')
    parsed = parse_dbt_yaml(source + f"""\
      - name: gross-amount
        agg: sum
metrics:
  - name: active_revenue
    type: simple
    type_params:
      measure: {measure}
    filter: "{{{{ Dimension('true') }}}} = TRUE"
""")
    snapshot, = map_dbt_to_tessallite(parsed).bundle["models"]
    measures = {m["name"]: m for m in snapshot["measures"]}
    attribute = _attribute(snapshot, measures["active_revenue"])
    expression = attribute["expression"]
    tree = parse_one(expression, read="postgres")
    assert {c.name for c in tree.find_all(exp.Column)} == {"true", column}
    flag = next(c for c in snapshot["columns"] if c["column_name"] == "true")
    assert {r["column_id"] for r in snapshot["uda_column_refs"] if r["attribute_id"] == attribute["id"]} == {
        flag["id"], measures[measure]["source_column_id"],
    }
    rows = [{"true": True, column: 10}, {"true": False, column: 90}]
    assert execute(f"SELECT SUM({expression}) FROM orders", tables={"orders": rows}).rows == [(10,)]


@pytest.mark.parametrize("value", [0, 0.0])
def test_filtered_sum_preserves_numeric_zero(value):
    source = _ORDERS.replace("expr: amount", f"expr: {value}")
    parsed = parse_dbt_yaml(source + """\
metrics:
  - name: paid_revenue
    type: simple
    type_params:
      measure: revenue
    filter: "{{ Dimension('status') }} = 'paid'"
""")
    snapshot, = map_dbt_to_tessallite(parsed).bundle["models"]
    measures = {m["name"]: m for m in snapshot["measures"]}
    base = measures["revenue"]
    assert base["source_column_id"] is None
    assert _attribute(snapshot, base)["expression"] == str(value)
    attribute = _attribute(snapshot, measures["paid_revenue"])
    status = next(c for c in snapshot["columns"] if c["column_name"] == "status")
    assert {r["column_id"] for r in snapshot["uda_column_refs"] if r["attribute_id"] == attribute["id"]} == {
        status["id"],
    }
    rows = [{"status": "paid", "revenue": 10}, {"status": "pending", "revenue": 90}]
    query = f"SELECT SUM({attribute['expression']}) FROM orders"
    assert execute(query, tables={"orders": rows}).rows == [(0,)]


@pytest.mark.parametrize(
    "metric_name, measure, condition, reason",
    [
        ("vip_revenue", "revenue", "{{ Dimension('customer__tier') }} >= 3", "unsupported_filter"),
        ("late_revenue", "revenue", "{{ TimeDimension('order__ordered_at', 'day') }} > '2026-01-01'", "unsupported_filter"),
        ("revenue", "revenue", "{{ Dimension('status') }} = 'open'", "name_in_use"),
        ("completed_flag", "completed_orders_flag", "{{ Dimension('status') }} = 'open'", "base_measure_disabled"),
    ],
)
def test_filter_that_cannot_be_carried_is_named_and_creates_nothing(metric_name, measure, condition, reason):
    """Bug-14650: a filter on another model's dimension, a template, a taken name or a disabled base is reported, not guessed."""
    snapshot, warnings = _map(f"""\
        metrics:
          - name: {metric_name}
            type: simple
            type_params:
              measure: {measure}
            filter: "{condition}"
    """)
    assert [m["name"] for m in snapshot["measures"]] == ["revenue", "completed_orders_flag"]
    assert snapshot["user_defined_attributes"] == []
    assert all(not p.get("default_filters") for p in snapshot["personas"])
    skipped = [w for w in warnings if w.code == "dbt.metric_filter_skipped"]
    assert [(w.element, w.params["reason"]) for w in skipped] == [(metric_name, reason)]
    assert skipped[0].severity == "error"


@pytest.mark.parametrize("location", ["metric", "measure"], ids=["metric", "measure_input"])
@pytest.mark.parametrize("invalid_filter", ["false", "{where_sql_template: [status]}"])
def test_invalid_filter_declarations_refuse_the_import(location, invalid_filter):
    """Bug-14650 and Bug-14763: a malformed filter cannot produce an unfiltered metric or a server error."""
    invalid = f"filter: {invalid_filter}"
    measure = f"{{name: revenue, {invalid}}}" if location == "measure" else "revenue"
    metric_filter = invalid if location == "metric" else ""

    with pytest.raises(DbtParseError, match="filtered_revenue.*filter must contain"):
        _map(f"""\
            metrics:
              - name: filtered_revenue
                type: simple
                type_params:
                  measure: {measure}
                {metric_filter}
        """)


def test_filtered_textual_distinct_keeps_its_type_and_refuses_like():
    content = _ORDERS.replace("agg: sum\n        expr: amount", "agg: count_distinct\n        expr: LOWER(customer_code)")
    parsed = parse_dbt_yaml(content + textwrap.dedent("""\
        metrics:
          - name: active_customers
            type: simple
            type_params:
              measure: revenue
            filter: "{{ Dimension('status') }} = 'active'"
          - name: customers_by_pattern
            type: simple
            type_params:
              measure: revenue
            filter: "{{ Dimension('status') }} LIKE 'active%'"
          - name: customers_by_raw_column
            type: simple
            type_params:
              measure: revenue
            filter: "dbt_revenue = 'active'"
    """))
    result = map_dbt_to_tessallite(parsed)
    model, = result.bundle["models"]
    measure = next(row for row in model["measures"] if row["name"] == "active_customers")
    attribute = _attribute(model, measure)
    assert measure["default_agg"] == "count_distinct"
    assert attribute["output_data_type"] == "varchar"
    assert len(model["user_defined_attributes"]) == 2  # Base value and the supported filter.
    assert {row["name"] for row in model["measures"]} == {"revenue", "completed_orders_flag", "active_customers"}
    assert [w.element for w in result.warnings if w.code == "dbt.metric_filter_imported"] == ["active_customers"]
    skipped = {w.element: w.params["reason"] for w in result.warnings if w.code == "dbt.metric_filter_skipped"}
    assert "LIKE" in skipped["customers_by_pattern"]
    assert "conflicts with a computed attribute" in skipped["customers_by_raw_column"]
