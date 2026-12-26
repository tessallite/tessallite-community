"""Shared cases for importer-to-rehydrator integration coverage (F-020-E2).

Each case turns an ecosystem importer (dbt, Cube, AtScale, native YAML, data
catalog) through its parser+mapper and yields a model snapshot. The DB-backed
test in ``tests/integration/test_importer_rehydration_harness.py`` then runs
every snapshot through the real ``prepare_snapshot_for_import`` +
``rehydrate_into_live`` path against a throwaway Postgres schema, proving the
importers keep emitting ORM-aligned, rehydratable snapshots.

After the B14/H23 import/export remediation (F-020-02/03/04/07 fixed) all five
importers rehydrate cleanly, so no case carries an ``expected_failure`` marker.
"""
from __future__ import annotations

import textwrap
from dataclasses import dataclass
from typing import Callable

import httpx

from src.api._catalog_reply import catalog_tables
from shared.importers.atscale_mapper import map_atscale_to_tessallite
from shared.importers.atscale_parser import parse_sml_project
from shared.importers.cube_mapper import map_cube_to_tessallite
from shared.importers.cube_parser import parse_cube_yaml
from shared.importers.dbt_mapper import map_dbt_to_tessallite
from shared.importers.dbt_parser import parse_dbt_yaml
from shared.model_snapshot.yaml_deserialiser import parse_model_yaml
from src.api._file_import_persist import _seed_fact_groups
from src.api.catalog_import import _catalog_to_bundle


@dataclass(frozen=True)
class ImporterRehydrationCase:
    name: str
    build_snapshot: Callable[[], dict]
    inject_project_connection: bool = True


def _as_the_import_persists_it(build: Callable[[], dict]) -> Callable[[], dict]:
    """The snapshot as the product's import hands it to the rehydrator: an
    imported model without fact groups starts with the suggested ones
    (``_seed_fact_groups``). Without that step every fact is outside a group
    and the rehydrator refuses the model."""
    def built() -> dict:
        snapshot = build()
        _seed_fact_groups(snapshot)
        return snapshot
    return built


def importer_rehydration_cases() -> list[ImporterRehydrationCase]:
    """Return the importer snapshots that must stay DB-rehydratable."""
    return [
        ImporterRehydrationCase(name, _as_the_import_persists_it(build))
        for name, build in (
            ("dbt", _build_dbt_snapshot),
            ("cube-with-join", _build_cube_snapshot),
            ("atscale", _build_atscale_snapshot),
            ("yaml-roundtrip", _build_yaml_snapshot),
            ("catalog", _build_catalog_snapshot),
        )
    ]


def _build_dbt_snapshot() -> dict:
    parsed = parse_dbt_yaml(
        textwrap.dedent(
            """\
            semantic_models:
              - name: orders
                model: ref('stg_orders')
                entities:
                  - name: order
                    type: primary
                    expr: order_id
                dimensions:
                  - name: order_date
                    type: time
                    type_params:
                      time_granularity: day
                  - name: status
                    type: categorical
                  - name: customer
                    type: categorical
                    expr: customer_id
                measures:
                  - name: order_total
                    agg: sum
                    expr: amount
                  - name: order_count
                    agg: count
                  - name: count_true
                    agg: sum_boolean
                    expr: is_complete
                  - name: customers
                    agg: count_distinct
                    expr: customer_id
                  - name: normalized_customers
                    agg: count_distinct
                    expr: LOWER(customer_code)
            metrics:
              - name: completed_total
                type: simple
                type_params:
                  measure: order_total
                filter: "{{ Dimension('order__status') }} = 'completed'"
              - name: completed_customers
                type: simple
                type_params:
                  measure: normalized_customers
                filter: "{{ Dimension('status') }} = 'completed'"
            """
        )
    )
    return map_dbt_to_tessallite(parsed).bundle["models"][0]


def _build_cube_snapshot() -> dict:
    parsed = parse_cube_yaml(
        textwrap.dedent(
            """\
            cubes:
              - name: orders
                sql_table: public.orders
                measures:
                  - name: count
                    type: count
                  - name: total_amount
                    sql: amount
                    type: sum
                  - name: cumulative_amount
                    sql: amount
                    type: running_total
                  - name: weekly_amount
                    sql: amount
                    type: sum
                    rolling_window:
                      trailing: 7 day
                  - name: completed_amount
                    sql: amount
                    type: sum
                    filters:
                      - sql: "{CUBE}.status = 'completed'"
                  - name: completed_orders
                    sql: "{CUBE}.id"
                    type: count_distinct
                    filters:
                      - sql: "{CUBE}.status = 'completed'"
                      - sql: "{CUBE}.sales_channel <> 'test'"
                  - name: completed_customers
                    sql: "LOWER({CUBE}.customer_code)"
                    type: count_distinct
                    filters:
                      - sql: "{CUBE}.status = 'completed'"
                  - name: completed_comments
                    sql: "{CUBE}.comment_text"
                    type: count
                    filters:
                      - sql: "{CUBE}.status = 'completed'"
                dimensions:
                  - name: id
                    sql: id
                    type: number
                    primary_key: true
                  - name: user_id
                    sql: user_id
                    type: number
                  - name: created_at
                    sql: created_at
                    type: time
                  - name: customer_code
                    type: string
                joins:
                  - name: users
                    sql: "{CUBE}.user_id = {users}.id"
                    relationship: many_to_one
            """
        )
    )
    return map_cube_to_tessallite(parsed).bundle["models"][0]


def _build_atscale_snapshot() -> dict:
    files = {
        "datasets/fact_orders.yml": textwrap.dedent(
            """\
            unique_name: fact_orders
            object_type: dataset
            label: fact_orders
            table: fact_orders
            columns:
              - name: order_id
                data_type: long
              - name: customer_id
                data_type: long
              - name: amount
                data_type: "decimal(18,2)"
              - name: discount
                data_type: "decimal(18,2)"
              - name: net_amount
                data_type: "decimal(18,2)"
                sql: amount - discount
            """
        ),
        "datasets/dim_customer.yml": textwrap.dedent(
            """\
            unique_name: dim_customer
            object_type: dataset
            label: dim_customer
            table: dim_customer
            columns:
              - name: customer_id
                data_type: long
              - name: customer_name
                data_type: string
            """
        ),
        "dimensions/customer.yml": textwrap.dedent(
            """\
            unique_name: Customer
            object_type: dimension
            label: Customer
            hierarchies:
              - unique_name: Customer Hierarchy
                folder: Customers
                levels:
                  - unique_name: Customer
            level_attributes:
              - unique_name: Customer
                dataset: dim_customer
                name_column: customer_name
                key_columns:
                  - customer_id
            """
        ),
        "metrics/total_amount.yml": textwrap.dedent(
            """\
            unique_name: total_amount
            object_type: metric
            label: Total Amount
            calculation_method: sum
            dataset: fact_orders
            column: amount
            """
        ),
        "metrics/net_amount.yml": textwrap.dedent(
            """\
            unique_name: net_amount
            object_type: metric
            label: Net Amount
            calculation_method: sum
            dataset: fact_orders
            column: net_amount
            is_hidden: true
            """
        ),
        "calculations/amount_ytd.yml": textwrap.dedent(
            """\
            unique_name: Amount YTD
            object_type: metric_calc
            label: Amount YTD
            expression: "PeriodsToDate([Date].[Year], [Measures].[total_amount])"
            """
        ),
        "metrics/amount_stddev.yml": textwrap.dedent(
            """\
            unique_name: amount_stddev
            object_type: metric
            label: Amount stddev
            calculation_method: stddev_pop
            dataset: fact_orders
            column: amount
            """
        ),
        "models/orders.yml": textwrap.dedent(
            """\
            unique_name: Orders
            object_type: model
            label: Orders
            relationships:
              - unique_name: orders_customer
                role_play: "Billing {0}"
                from:
                  dataset: fact_orders
                  join_columns:
                    - customer_id
                to:
                  dimension: Customer
                  level: Customer
            metrics:
              - unique_name: total_amount
                folder: Measures
              - unique_name: amount_stddev
              - unique_name: net_amount
              - unique_name: Amount YTD
            """
        ),
    }
    return map_atscale_to_tessallite(parse_sml_project(files)).bundle["models"][0]


def _build_yaml_snapshot() -> dict:
    return parse_model_yaml(
        textwrap.dedent(
            """\
            model:
              name: sales
              display_name: Sales
            tables:
              - name: orders
                source_table: public.orders
                role: fact
                columns:
                  - {name: customer_id, data_type: bigint}
                  - {name: amount, data_type: "numeric(18,2)"}
              - name: customers
                source_table: public.customers
                role: dim_detail
                columns:
                  - {name: customer_id, data_type: bigint, primary_key: true}
                  - {name: customer_name, data_type: character varying}
            joins:
              - left: orders
                right: customers
                "on": orders.customer_id = customers.customer_id
                type: many-to-one
            dimensions:
              - name: customer_name
                table: customers
                column: customer_name
                type: text
            measures:
              - name: total_amount
                table: orders
                column: amount
                aggregation: sum
            hierarchies:
              - name: Customer
                type: explicit
                levels:
                  - name: Customer
                    column: customers.customer_name
            """
        )
    )


def _build_catalog_snapshot() -> dict:
    import uuid as _uuid

    bundle, _, _, _ = _catalog_to_bundle(
        catalog_tables(httpx.Response(200, json={"data": [
            {
                "name": "orders",
                **qualifiers,
                "columns": [
                    {"name": "received_at", "dataType": "TIMESTAMPZ",
                     "dataTypeDisplay": "timestamp with time zone"},
                    {"name": "sent_at", "dataType": "TIMESTAMPZ"},
                    {"name": "recorded_at", "dataType": "TIMESTAMP",
                     "dataTypeDisplay": "timestamp(6) without time zone"},
                    {"name": "opening_time", "dataType": "TIME"},
                    {"name": "ordered", "dataType": "DATE"},
                    {"name": "amount", "dataType": "NUMERIC"},
                ],
            }
            for qualifiers in (
                {"databaseSchema": {"name": "sales"}},
                {"databaseSchema": {"name": "finance"}},
                {"database": {"name": "sales_eu"}, "databaseSchema": {"name": "public"}},
                {"fullyQualifiedName": "warehouse.sales_us.public.orders"},
            )
        ]}), "OpenMetadata") + catalog_tables(httpx.Response(200, json={
            "data": {"search": {"searchResults": [{"entity": {
                "name": "events",
                "schemaMetadata": {"fields": [
                    {"fieldPath": "elapsed", "nativeDataType": "interval"},
                    {"fieldPath": "location", "nativeDataType": "point"},
                    {"fieldPath": "stamp", "nativeDataType": "timestamp"},
                    {"fieldPath": "revision", "nativeDataType": "rowversion"},
                    {"fieldPath": "order_date", "nativeDataType": "date"},
                    {"fieldPath": "recorded_at", "nativeDataType": "timestamp without time zone"},
                    {"fieldPath": "received_at", "nativeDataType": "timestamp with time zone"},
                    {"fieldPath": "opening_time", "nativeDataType": "time"},
                    {"fieldPath": "registered_at", "nativeDataType": "smalldatetime"},
                ]},
            }}]}},
        }), "DataHub"),
        str(_uuid.uuid4()),
        "catalog-orders",
        "Catalog Orders",
    )
    return bundle["models"][0]
