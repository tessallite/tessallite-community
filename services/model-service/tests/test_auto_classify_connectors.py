"""Auto-classify heuristics work on every connector, not just PostgreSQL (F-014-02).

Before this fix the type vocabulary only recognised PostgreSQL spellings, so a
BigQuery ``float64`` amount, a Snowflake ``timestamp_ntz`` order date, or a SQL
Server ``bit`` flag were silently misclassified — measures and time dimensions
were lost. These tests pin the corrected behaviour using each connector's native
type spellings, plus the cardinality SQL builder shared across connectors.

Pure-function tests: no FastAPI, no DB.
"""
from __future__ import annotations

import pytest

from src.api.connections import (
    _apply_role_suggestions,
    _classify_table,
    _suggest_agg,
    _suggest_role,
)


def _col(name, dtype, distinct=None, *, pk=False, fk=False):
    col = {
        "column_name": name,
        "data_type": dtype,
        "is_nullable": True,
        "approx_distinct": distinct,
    }
    # Bug-10643: key-ness comes from the source's declared constraints, which
    # ``profile_table`` stamps on each column; never from a name suffix.
    if pk:
        col["is_primary_key"] = True
    if fk:
        col["is_foreign_key"] = True
    return col


# ---------------------------------------------------------------------------
# _suggest_role: native spellings per connector resolve to the right role
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("dtype", [
    "timestamp without time zone",  # PG
    "datetime",                      # BigQuery / SQL Server
    "timestamp_ntz",                 # Snowflake
    "timestamp",                     # Spark
])
def test_date_columns_are_time_dimensions_on_every_connector(dtype):
    assert _suggest_role("order_date", dtype, "fact", 365, 100_000) == "time_dimension"


@pytest.mark.parametrize("dtype", [
    "boolean",  # PG / Snowflake / Spark
    "bool",     # BigQuery
    "bit",      # SQL Server
])
def test_boolean_columns_are_dimensions_on_every_connector(dtype):
    assert _suggest_role("is_active", dtype, "fact", 2, 100_000) == "dimension"


@pytest.mark.parametrize("dtype", [
    "double precision",  # PG
    "float64",           # BigQuery
    "number",            # Snowflake
    "decimal",           # SQL Server
    "numeric(10,2)",     # PostgreSQL/Redshift bounded discovery
    "decimal(18,0)",
    "double",            # Spark
])
def test_numeric_measure_name_is_measure_on_every_connector(dtype):
    # The headline regression: a numeric amount column in a fact table must
    # become a measure regardless of how the connector spells the type.
    assert _suggest_role("total_amount", dtype, "fact", 90_000, 100_000) == "measure"


@pytest.mark.parametrize("dtype", ["int64", "number", "int", "bigint", "integer"])
def test_declared_key_columns_stay_dimensions_regardless_of_numeric_spelling(dtype):
    # Bug-9981: a low-cardinality FK stays a dimension on every spelling; a
    # high-cardinality fact FK is a detail field (see the Bug-9981 tests below).
    # Bug-10643: the key is the source's declaration, passed as ``is_key``.
    assert _suggest_role("customer_id", dtype, "fact", 50, 100_000, is_key=True) == "dimension"
    assert _suggest_role("customer_id", dtype, "dim_detail", 5000, 100_000, is_key=True) == "dimension"


def test_column_names_never_decide_role_or_aggregation():
    # Bug-10643: names that contain "rate", "score", "_id", "name" etc. carry
    # no meaning. Same type and cardinality -> same suggestion, and a proposed
    # measure always gets the neutral SUM default for the modeller to confirm.
    names = [
        "corporate_revenue", "generated_revenue", "migrated_amount",
        "conversion_rate", "unit_price", "risk_score", "vendor_id", "val",
    ]
    cols = [_col(n, "numeric", 90_000) for n in names]
    _apply_role_suggestions(cols, "fact", 100_000)
    assert {(c["suggested_role"], c["suggested_agg"]) for c in cols} == {("measure", "sum")}
    assert _classify_table("product_catalog", [_col("x", "varchar", 10)], 50) == \
        _classify_table("fact_orders", [_col("x", "varchar", 10)], 50)


def test_non_pg_numeric_no_name_hint_in_fact_defaults_to_measure():
    # Snowflake NUMBER with no name hint, high cardinality, fact table -> measure.
    assert _suggest_role("val", "number", "fact", 80_000, 100_000) == "measure"


# ---------------------------------------------------------------------------
# _classify_table: a fact-shaped table on Snowflake classifies as fact
# ---------------------------------------------------------------------------

def test_snowflake_fact_table_classifies_as_fact():
    cols = [
        _col("order_id", "number", 100_000),
        _col("customer_id", "number", 5_000),
        _col("order_ts", "timestamp_ntz", 90_000),
        _col("ship_ts", "timestamp_ntz", 90_000),
        _col("amount", "number", 70_000),
        _col("quantity", "number", 200),
    ]
    # Without F-014-02, number/timestamp_ntz were unrecognised: numeric_ratio and
    # date-presence signals collapsed and this fact table mis-scored.
    assert _classify_table("fact_orders", cols, 1_000_000) == "fact"


def test_bigquery_fact_table_emits_measures():
    cols = [
        _col("event_id", "int64", 500_000, pk=True),
        _col("user_id", "int64", 20_000, fk=True),
        _col("event_time", "datetime", 400_000),
        _col("revenue", "float64", 300_000),
        _col("clicks", "int64", 100),
    ]
    classification = _classify_table("fact_events", cols, 2_000_000)
    _apply_role_suggestions(cols, classification, 2_000_000)
    by_name = {c["column_name"]: c for c in cols}
    assert classification == "fact"
    assert by_name["revenue"]["suggested_role"] == "measure"
    assert by_name["event_time"]["suggested_role"] == "time_dimension"
    # Bug-9981: 20,000 users (1% of rows) in a fact table is a detail field,
    # not an automatically proposed grouping dimension.
    assert by_name["user_id"]["suggested_role"] == "ignore"


def test_sqlserver_dimension_table_no_false_measures():
    cols = [
        _col("country_id", "int", 200, pk=True),
        _col("country_name", "nvarchar", 200),
        _col("region", "nvarchar", 8),
        _col("is_eu", "bit", 2),
    ]
    classification = _classify_table("dim_country", cols, 200)
    _apply_role_suggestions(cols, classification, 200)
    assert classification.startswith("dim")
    # Only the declared key is numeric -> no measures invented.
    assert all(c["suggested_role"] != "measure" for c in cols)


# ---------------------------------------------------------------------------
# Degradation: when cardinality is absent the heuristics still run on type
# ---------------------------------------------------------------------------

def test_suggestions_still_produced_without_cardinality():
    # approx_distinct=None (cardinality probe unavailable) must not crash and the
    # type signal still classifies a measure, even when row_count is also unknown.
    for row_count in (50_000, None):
        cols = [
            _col("sale_id", "number", None, pk=True),
            _col("customer_id", "number", None, fk=True),
            _col("sale_ts", "timestamp_ntz", None),
            _col("ship_ts", "timestamp_ntz", None),
            _col("amount", "number", None),
            _col("quantity", "number", None),
        ]
        classification = _classify_table("fact_sales", cols, row_count)
        _apply_role_suggestions(cols, classification, row_count)
        by_name = {c["column_name"]: c for c in cols}
        assert classification == "fact"
        assert by_name["amount"]["suggested_role"] == "measure"
        assert by_name["sale_ts"]["suggested_role"] == "time_dimension"
        assert by_name["amount"]["cardinality_ratio"] is None


# ---------------------------------------------------------------------------
# _suggest_agg
# ---------------------------------------------------------------------------

def test_suggest_agg_is_the_neutral_sum_default():
    # Bug-10643: no name-based AVG guess; the modeller confirms per measure.
    assert _suggest_agg("amount", "number") == "sum"
    assert _suggest_agg("unit_price", "float64") == "sum"
    assert _suggest_agg("conversion_rate", "double") == "sum"
    assert _suggest_agg("corporate_revenue", "numeric") == "sum"


# ---------------------------------------------------------------------------
# Bug-9981: profiling uses the shared fact-detail rule
# ---------------------------------------------------------------------------

def test_profile_does_not_propose_high_cardinality_fact_detail_fields():
    cols = [
        _col("payment_id", "bigint", 100_000, pk=True),
        _col("merchant_name", "varchar", 99_980),
        _col("payment_reference", "varchar", 100_000),
        _col("account_number_masked", "varchar", 9_828),
        _col("status", "varchar", 6),
        _col("channel", "varchar", 4),
        _col("transaction_ts", "timestamp", 100_000),
        _col("amount", "numeric", 90_000),
    ]
    _apply_role_suggestions(cols, "fact", 100_000)
    roles = {c["column_name"]: c["suggested_role"] for c in cols}
    assert roles == {
        "payment_id": "ignore",
        "merchant_name": "ignore",
        "payment_reference": "ignore",
        "account_number_masked": "ignore",
        "status": "dimension",
        "channel": "dimension",
        "transaction_ts": "time_dimension",
        "amount": "measure",
    }


def test_profile_keeps_detail_fields_as_dimensions_outside_fact_tables():
    for table_class in ("dim_detail", "dim_aggregate"):
        assert _suggest_role("population", "number", table_class, 999, 1000) == "dimension"
    assert _suggest_role("merchant_name", "varchar", "dim_detail", 99_980, 100_000) == "dimension"
    # Unknown cardinality keeps the type suggestion.
    assert _suggest_role("merchant_name", "varchar", "fact", None, 100_000) == "dimension"
