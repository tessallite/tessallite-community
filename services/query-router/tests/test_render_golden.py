"""Offline query rendering and result checks across target dialects.

Parse each statement in its target dialect and execute its SQLite translation
against known rows. Check ordered results only where the query requests order.

Three offline-driveable producing paths are exercised:

* **source** — ``rewrite_for_source`` -> ``_build_source_sql``.  PostgreSQL is
  built logically then transpiled once at the boundary, so these render for
  ALL four dialects.
* **passthrough / SELECT *** — ``rewrite_for_source`` preserves caller clauses
  over the existing bound model relation when needed, with physical-reference
  table substitution as the fallback. Complex passthrough is pinned for
  ``postgres`` only (and SELECT * for ``postgres`` + ``bigquery``); remaining
  cross-dialect passthrough expansions are tracked in the catalog G-series.
* **aggregate** — ``rewrite_for_aggregate`` against a pre-materialised
  aggregate definition.  Rendered for all four dialects.

Shapes that route through a *different* subsystem with its own dedicated test
suite (security wrap, pocket matcher, DAX translator, multi-source) are NOT
rendered here; they are enumerated in :data:`SHAPE_COVERAGE` with their
owning suite, and :func:`test_all_30_shapes_accounted_for` asserts the full
1..30 set is covered so nothing is silently descoped.

The FakeDB scaffold mirrors the proven pattern in ``test_calculated_rewrite.py``
(dispatches ``select(Model)`` to pre-seeded row lists, supports ``db.get``).
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import sqlite3
import types
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest
from label_ids import label_id, orm_row
from period_test_hierarchy import adapt_extracts, register_extract
from result_fakes import ScalarResult
import sqlglot
from sqlglot import exp

from src.ir.logical_query import (
    BoundQuery,
    LogicalFilter,
    LogicalQuery,
    SelectExpression,
    SemanticBindingError,
    raw_query_statement,
)
from src.parsing.sql_parser import parse_sql_to_ir
from src.rewrite.query_rewriter import (
    _build_persona_star_sql,
    _build_source_sql,
    rewrite_for_aggregate,
    rewrite_for_source,
)

from shared.db.models import (
    DataSource,
    Dimension,
    Join,
    Measure,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
)

MODEL_ID = label_id("model-golden")
MODEL_SLUG = "golden"
ALL_DIALECTS = ["postgres", "bigquery", "spark", "tsql"]
PG_ONLY = ["postgres"]
PG_BQ = ["postgres", "bigquery"]


# ---------------------------------------------------------------------------
# Fake DB scaffold
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return ScalarResult(self._rows)

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class FakeDB:
    def __init__(self, *, tables=None, columns=None, joins=None, udas=None,
                 measures=None, dimensions=None, sources=None, connections=None):
        self.tables = list(tables or [])
        self.columns = list(columns or [])
        self.joins = list(joins or [])
        self.udas = list(udas or [])
        self.measures = list(measures or [])
        self.dimensions = list(dimensions or [])
        self.sources = list(sources or [])
        self.connections = list(connections or [])

    async def execute(self, stmt):
        entity = stmt.column_descriptions[0]["entity"]
        if entity is ModelTable:
            return _Result(self.tables)
        if entity is ModelColumn:
            return _Result(self.columns)
        if entity is Join:
            return _Result(self.joins)
        if entity is UserDefinedAttribute:
            return _Result(self.udas)
        if entity is Measure:
            return _Result(self.measures)
        if entity is Dimension:
            return _Result(self.dimensions)
        if entity is DataSource:
            return _Result(self.sources)
        raise AssertionError(f"Unexpected entity: {entity!r}")

    async def get(self, model_cls, pk):
        pool = {ModelTable: self.tables, ModelColumn: self.columns,
                DataSource: self.sources}.get(model_cls, [])
        for row in pool:
            if getattr(row, "id", None) == pk:
                return row
        return None


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------



def _tbl(id_, physical_name, alias, table_type="fact"):
    return types.SimpleNamespace(
        id=id_, model_id=MODEL_ID, physical_name=physical_name,
        alias=alias, table_type=table_type, source_id=label_id("src-1"),
    )


def _col(id_, table_id, column_name, data_type="text"):
    return types.SimpleNamespace(
        id=label_id(id_), model_table_id=label_id(table_id), column_name=column_name,
        data_type=data_type,
    )


def _dim(name, *, source_column_id=None, user_defined_attribute_id=None,
         is_time_dim=False):
    return types.SimpleNamespace(
        id=label_id(f"d-{name}"), model_id=MODEL_ID, name=name,
        source_column_id=source_column_id,
        user_defined_attribute_id=user_defined_attribute_id,
        calc_expression=None, is_time_dim=is_time_dim, time_grain=None,
    )


def _meas(name, *, default_agg="sum", source_column_id=None,
          user_defined_attribute_id=None, measure_type="standard"):
    return types.SimpleNamespace(
        id=label_id(f"m-{name}"), model_id=MODEL_ID, name=name,
        default_agg=default_agg, is_additive=True,
        measure_type=measure_type,
        source_column_id=label_id(source_column_id) if source_column_id is not None else None,
        user_defined_attribute_id=label_id(user_defined_attribute_id) if user_defined_attribute_id is not None else None,
        expression=None, calc_agg_mode=None, variant_kind=None,
        variant_of_measure_id=None, variant_n=None,
        semi_additive_behavior=None,
    )


def _uda(id_, name, table_id, expression, *, output_data_type=None,
         validated=True, validation_error=None):
    return types.SimpleNamespace(
        id=label_id(id_), model_id=MODEL_ID, name=name, table_id=label_id(table_id),
        expression=expression, validated=validated,
        validation_error=validation_error, output_data_type=output_data_type,
    )


def _se(raw_text, *, classification, alias=None, agg_function=None,
        inner_column=None, inner_literal=None):
    return SelectExpression(
        raw_text=raw_text, alias=alias, classification=classification,
        agg_function=agg_function, inner_column=inner_column,
        inner_literal=inner_literal,
    )


def _bound(*, measures, dimensions=None, filters=None, grain=None,
           order_by=None, limit=None, offset=None, raw_query="SELECT 1",
           select_expressions=None, input_dialect="postgres",
           from_tables=None, has_passthrough_expressions=False,
           has_distinct=False, having_raw=None, select_star=False,
           has_unresolvable_order=False):
    dims = dimensions or []
    model = types.SimpleNamespace(
        id=MODEL_ID, slug=MODEL_SLUG, display_name="golden",
        deployed_version_id=label_id("v1"),
    )
    lq = LogicalQuery(
        model_id=str(MODEL_ID), protocol="jdbc", raw_query=raw_query,
        requested_measures=[m.name for m in measures],
        requested_dimensions=[d.name for d in dims],
        filters=filters or [],
        grain=grain if grain is not None else [d.name for d in dims],
        order_by=order_by or [], limit=limit, offset=offset,
        query_fingerprint="fp-golden",
        select_expressions=select_expressions or [],
        from_tables=from_tables or [],
        input_dialect=input_dialect,
        has_distinct=has_distinct,
        having_raw=having_raw,
        select_star=select_star,
        has_unresolvable_order=has_unresolvable_order,
    )
    return BoundQuery(
        logical_query=lq, model=model, resolved_measures=measures,
        resolved_dimensions=dims, resolved_filters=filters or [],
        resolved_dimensions_by_name={d.name: d for d in dims},
        has_passthrough_expressions=has_passthrough_expressions,
    )


def _fact_db(*, dimensions=(), measures=(), udas=()):
    fact = _tbl(label_id("t-fact"), "demo.sales", "f")
    cols = [
        _col(label_id("c-region"), label_id("t-fact"), "region"),
        _col(label_id("c-amount"), label_id("t-fact"), "amount", data_type="numeric"),
        _col(label_id("c-qty"), label_id("t-fact"), "qty", data_type="integer"),
    ]
    return FakeDB(tables=[fact], columns=cols, measures=list(measures),
                  dimensions=list(dimensions), udas=list(udas))


def _single_implicit_fact_db(*, dimensions=()):
    """One table with no explicit fact designation (Bug-8614 contract)."""
    table = _tbl(label_id("t-single"), "demo.modely", "m", table_type="dim_detail")
    cols = [_col(label_id("c-risk"), label_id("t-single"), "risk_score_name")]
    return FakeDB(tables=[table], columns=cols, dimensions=list(dimensions))


def _join_db(*, dimensions=(), measures=(),
             fact_key="country_id", fact_key_type="integer",
             dim_key="id", dim_key_type="integer"):
    """Fact (demo.sales / alias 'f') joined to a dimension table
    (demo.country / alias 'd') on ``fact_key = dim_key``.  Varying the key
    data types drives the DATE/TIMESTAMP join-coercion path (#34)."""
    fact = _tbl(label_id("t-fact"), "demo.sales", "f", table_type="fact")
    dimt = _tbl(label_id("t-dim"), "demo.country", "d", table_type="dimension")
    cols = [
        _col(label_id("c-region"), label_id("t-fact"), "region"),
        _col(label_id("c-amount"), label_id("t-fact"), "amount", data_type="numeric"),
        _col(label_id("c-qty"), label_id("t-fact"), "qty", data_type="integer"),
        _col(label_id("c-fkey"), label_id("t-fact"), fact_key, data_type=fact_key_type),
        _col(label_id("c-dkey"), label_id("t-dim"), dim_key, data_type=dim_key_type),
        _col(label_id("c-cname"), label_id("t-dim"), "country_name"),
        _col(label_id("c-fperiod"), label_id("t-dim"), "fiscal_period"),
    ]
    join = types.SimpleNamespace(
        id=label_id("j-1"), model_id=MODEL_ID,
        left_table_id=label_id("t-fact"), left_column_id=label_id("c-fkey"),
        right_table_id=label_id("t-dim"), right_column_id=label_id("c-dkey"),
        join_type="inner",
    )
    return FakeDB(tables=[fact, dimt], columns=cols, joins=[join],
                  measures=list(measures), dimensions=list(dimensions))


# ---------------------------------------------------------------------------
# Aggregate-path scaffold (rewrite_for_aggregate is pure / offline).
# ---------------------------------------------------------------------------


def _agg_col(measure_name, stat_type):
    return types.SimpleNamespace(
        physical_col_name=f"{measure_name}__{stat_type}",
        stat_type=stat_type,
        measure=types.SimpleNamespace(name=measure_name) if measure_name else None,
    )


def _aggregate(grain, columns):
    return types.SimpleNamespace(
        id=label_id("agg-golden"), grain=list(grain), columns=list(columns),
        status="active", physical_table_name="agg_golden",
        target_schema="aggregates", persona_id=None,
    )


def _agg_bind(sql, measures, dimensions, *, filters=None):
    lq = parse_sql_to_ir(sql, MODEL_ID)
    model = types.SimpleNamespace(
        id=MODEL_ID, slug=MODEL_SLUG, status="active",
        aggregations_enabled=True,
    )
    return BoundQuery(
        logical_query=lq, model=model, resolved_measures=measures,
        resolved_dimensions=dimensions, resolved_filters=filters or [],
        resolved_dimensions_by_name={d.name: d for d in dimensions},
    )


# ---------------------------------------------------------------------------
# Source-path scenarios  (rewrite_for_source -> _build_source_sql; all dialects)
# ---------------------------------------------------------------------------


def _s_group_by_sum():  # shape 1
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region], grain=["region"],
        raw_query='SELECT region, SUM(amount) AS total FROM sales GROUP BY region',
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
            _se('SUM(amount)', classification="analytical", alias="total",
                agg_function="sum", inner_column="amount"),
        ],
    )
    return bq, _fact_db(dimensions=[region], measures=[amount])


def _s_multi_agg():  # shape 2
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], grain=[],
        raw_query="SELECT MIN(amount), MAX(amount) FROM sales",
        select_expressions=[
            _se('MIN(amount)', classification="analytical", agg_function="min",
                inner_column="amount"),
            _se('MAX(amount)', classification="analytical", agg_function="max",
                inner_column="amount"),
        ],
    )
    return bq, _fact_db(measures=[amount])


def _s_count_star():  # shape 4
    rc = _meas("__row_count", default_agg="count")
    bq = _bound(
        measures=[rc], from_tables=["sales"],
        raw_query="SELECT COUNT(*) FROM sales",
        select_expressions=[
            _se("COUNT(*)", classification="literal", agg_function="count",
                inner_literal="*"),
        ],
    )
    return bq, _fact_db(measures=[rc])


def _s_global_sum():  # shape 6
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], grain=[],
        raw_query="SELECT SUM(amount) AS total FROM sales",
        select_expressions=[
            _se("SUM(amount)", classification="analytical", alias="total",
                agg_function="sum", inner_column="amount"),
        ],
    )
    return bq, _fact_db(measures=[amount])


def _s_distinct():  # shape 16
    region = _dim("region", source_column_id=label_id("c-region"))
    bq = _bound(
        measures=[], dimensions=[region], grain=["region"], has_distinct=True,
        raw_query="SELECT DISTINCT region FROM sales",
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
        ],
    )
    return bq, _fact_db(dimensions=[region])


def _s_dim_only_group_by():  # Bug-7015 regression
    """Dimension-only GROUP BY (no measures) must preserve the GROUP BY."""
    region = _dim("region", source_column_id=label_id("c-region"))
    bq = _bound(
        measures=[], dimensions=[region], grain=["region"],
        raw_query="SELECT region FROM sales GROUP BY region",
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
        ],
    )
    return bq, _fact_db(dimensions=[region])


def _s_having():  # shape 17
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region], grain=["region"],
        having_raw="HAVING SUM(amount) > 100",
        raw_query="SELECT region, SUM(amount) FROM sales GROUP BY region "
                  "HAVING SUM(amount) > 100",
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
            _se('SUM(amount)', classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    return bq, _fact_db(dimensions=[region], measures=[amount])


def _s_order_limit():  # shapes 18 + 19
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region], grain=["region"],
        order_by=[("region", "asc")], limit=10, offset=5,
        raw_query="SELECT region, SUM(amount) FROM sales GROUP BY region "
                  "ORDER BY region ASC LIMIT 10 OFFSET 5",
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
            _se('SUM(amount)', classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    return bq, _fact_db(dimensions=[region], measures=[amount])


def _s_filter_eq():  # filter predicate (eq) on source path
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region], grain=["region"],
        filters=[LogicalFilter("region", "eq", "EMEA")],
        raw_query="SELECT region, SUM(amount) FROM sales "
                  "WHERE region = 'EMEA' GROUP BY region",
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
            _se('SUM(amount)', classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    return bq, _fact_db(dimensions=[region], measures=[amount])


def _s_filter_between():  # filter predicate (between) — Bug-918 path
    qty = _dim("qty", source_column_id=label_id("c-qty"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[qty], grain=[],
        filters=[LogicalFilter("qty", "between", [1, 100])],
        raw_query="SELECT SUM(amount) FROM sales WHERE qty BETWEEN 1 AND 100",
        select_expressions=[
            _se('SUM(amount)', classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    return bq, _fact_db(dimensions=[qty], measures=[amount])


# --- Tier-1 expansion: semantic WHERE operators (catalog #31) --------------
# Existing filter_eq / filter_between already cover eq + between.  These two
# scenarios exercise the remaining LogicalFilter operators so each one's
# per-dialect predicate rendering is pinned.


def _s_filter_ops_a():  # shape 31 — gt / lte / neq / in / is_not_null
    region = _dim("region", source_column_id=label_id("c-region"))
    qty = _dim("qty", source_column_id=label_id("c-qty"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region, qty], grain=["region"],
        filters=[
            LogicalFilter("qty", "gt", 5),
            LogicalFilter("qty", "lte", 100),
            LogicalFilter("region", "neq", "X"),
            LogicalFilter("region", "in", ["EMEA", "APAC"]),
            LogicalFilter("region", "is_not_null", None),
        ],
        raw_query="SELECT region, SUM(amount) FROM sales "
                  "WHERE qty > 5 AND qty <= 100 AND region <> 'X' "
                  "AND region IN ('EMEA','APAC') AND region IS NOT NULL "
                  "GROUP BY region",
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
            _se('SUM(amount)', classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    return bq, _fact_db(dimensions=[region, qty], measures=[amount])


def _s_filter_ops_b():  # shape 31 — gte / lt / not_in / like / is_null
    region = _dim("region", source_column_id=label_id("c-region"))
    qty = _dim("qty", source_column_id=label_id("c-qty"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region, qty], grain=["region"],
        filters=[
            LogicalFilter("qty", "gte", 1),
            LogicalFilter("qty", "lt", 100),
            LogicalFilter("region", "not_in", ["ANTARCTICA"]),
            LogicalFilter("region", "like", "E%"),
            LogicalFilter("region", "is_null", None),
        ],
        raw_query="SELECT region, SUM(amount) FROM sales "
                  "WHERE qty >= 1 AND qty < 100 "
                  "AND region NOT IN ('ANTARCTICA') AND region LIKE 'E%' "
                  "AND region IS NULL GROUP BY region",
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
            _se('SUM(amount)', classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    return bq, _fact_db(dimensions=[region, qty], measures=[amount])


# --- Tier-1 expansion: single-source semantic join (catalog #33) -----------


def _s_join_basic():  # shape 33 — fact/dimension join, integer keys
    country = _dim("country_name", source_column_id=label_id("c-cname"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[country], grain=["country_name"],
        raw_query="SELECT country_name, SUM(amount) FROM sales "
                  "JOIN country ON sales.country_id = country.id "
                  "GROUP BY country_name",
        select_expressions=[
            _se('country_name', classification="passthrough",
                inner_column="country_name"),
            _se('SUM(amount)', classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    return bq, _join_db(dimensions=[country], measures=[amount])


# --- Tier-1 expansion: DATE/TIMESTAMP join coercion (catalog #34) ----------


def _s_join_date_coercion():  # shape 34 — TIMESTAMP fact key / DATE dim key
    period = _dim("fiscal_period", source_column_id=label_id("c-fperiod"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[period], grain=["fiscal_period"],
        raw_query="SELECT fiscal_period, SUM(amount) FROM sales "
                  "JOIN country ON sales.event_ts = country.cal_date "
                  "GROUP BY fiscal_period",
        select_expressions=[
            _se('fiscal_period', classification="passthrough",
                inner_column="fiscal_period"),
            _se('SUM(amount)', classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    db = _join_db(
        dimensions=[period], measures=[amount],
        fact_key="event_ts", fact_key_type="timestamp",
        dim_key="cal_date", dim_key_type="date",
    )
    return bq, db


# --- Tier-1 expansion: UDA-backed dimension / measure (catalog #35 / #36) ---


def _s_uda_dimension():  # shape 35 — UDA expression as a dimension
    cohort = _dim("cohort", user_defined_attribute_id=label_id("u-cohort"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    uda = _uda(label_id("u-cohort"), "cohort_bucket", label_id("t-fact"),
               "CASE WHEN amount > 100 THEN 'high' ELSE 'low' END")
    bq = _bound(
        measures=[amount], dimensions=[cohort], grain=["cohort"],
        raw_query="SELECT cohort, SUM(amount) FROM sales GROUP BY cohort",
        select_expressions=[
            _se('cohort', classification="passthrough", inner_column="cohort"),
            _se('SUM(amount)', classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    return bq, _fact_db(dimensions=[cohort], measures=[amount], udas=[uda])


def _s_uda_measure():  # shape 36 — UDA expression aggregated as a measure
    region = _dim("region", source_column_id=label_id("c-region"))
    profit = _meas("profit", default_agg="sum",
                   user_defined_attribute_id=label_id("u-profit"))
    uda = _uda(label_id("u-profit"), "profit_expr", label_id("t-fact"), "amount - qty")
    bq = _bound(
        measures=[profit], dimensions=[region], grain=["region"],
        raw_query="SELECT region, SUM(amount - qty) AS profit FROM sales "
                  "GROUP BY region",
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
            _se('SUM(amount - qty)', classification="analytical", alias="profit",
                agg_function="sum", inner_column="profit"),
        ],
    )
    return bq, _fact_db(dimensions=[region], measures=[profit], udas=[uda])


# --- Tier-1 expansion: date/time CAST filter coercion (catalog #108) -------


def _s_filter_cast_coercion():  # shape 108 — CAST(...AS DATE) col coerces value
    # A UDA dimension whose expression casts a TIMESTAMP column to DATE.  A
    # filter literal against it must be wrapped CAST(<lit> AS DATE) so a
    # DATE expression is not compared to a bare string/timestamp literal.
    event_day = _dim("event_day", user_defined_attribute_id=label_id("u-eventday"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    uda = _uda(label_id("u-eventday"), "event_day", label_id("t-fact"),
               "CAST(event_ts AS DATE)", output_data_type="date")
    bq = _bound(
        measures=[amount], dimensions=[event_day], grain=["event_day"],
        filters=[LogicalFilter("event_day", "eq", "2024-01-15")],
        raw_query="SELECT CAST(event_ts AS DATE) AS event_day, SUM(amount) "
                  "FROM sales WHERE CAST(event_ts AS DATE) = '2024-01-15' "
                  "GROUP BY event_day",
        select_expressions=[
            _se('event_day', classification="passthrough",
                inner_column="event_day"),
            _se('SUM(amount)', classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    return bq, _fact_db(dimensions=[event_day], measures=[amount], udas=[uda])


# ---------------------------------------------------------------------------
# Passthrough scenarios  (rewrite_for_source -> _substitute_table_names).
# Raw SQL references the model slug "golden"; the table is substituted with the
# physical reference and the rest is preserved verbatim (postgres-canonical).
# ---------------------------------------------------------------------------


def _pass(raw_query, *, select_star=False):
    bq = _bound(
        measures=[], dimensions=[], grain=[],
        from_tables=[MODEL_SLUG], raw_query=raw_query,
        has_passthrough_expressions=not select_star, select_star=select_star,
    )
    return bq, _fact_db()


def _s_detail():  # shape 7 — detail query, no aggregation
    return _pass("SELECT region, amount, qty FROM golden")


def _s_compound_ratio():  # shape 8 — SUM/SUM
    return _pass("SELECT SUM(amount) / SUM(qty) AS ratio FROM golden")


def _s_case_expr():  # shape 9 — CASE/COALESCE/UPPER
    return _pass(
        "SELECT CASE WHEN amount > 0 THEN 'pos' ELSE 'neg' END AS sign, "
        "COUNT(*) AS n FROM golden "
        "GROUP BY CASE WHEN amount > 0 THEN 'pos' ELSE 'neg' END"
    )


def _s_func_grain():  # shape 10 — function-grain GROUP BY
    return _pass(
        "SELECT EXTRACT(YEAR FROM ts) AS yr, COUNT(*) AS n FROM golden "
        "GROUP BY EXTRACT(YEAR FROM ts)"
    )


def _s_string_concat():  # shape 11 — string concatenation
    return _pass("SELECT region || '-' || region AS label FROM golden")


def _s_subquery():  # shape 12 — subquery wrapper
    return _pass(
        "SELECT sub.region FROM (SELECT region FROM golden) AS sub"
    )


def _s_cte():  # shape 13 — CTE
    return _pass(
        "WITH t AS (SELECT region, amount FROM golden) SELECT region FROM t"
    )


def _s_window():  # shape 14 — window function
    return _pass(
        "SELECT region, SUM(amount) OVER (PARTITION BY region) AS running "
        "FROM golden"
    )


def _s_select_star():  # shape 15 — SELECT *
    dimensions = [_dim("region", source_column_id=label_id("c-region"))]
    measures = [_meas(name, source_column_id=label_id(f"c-{name}")) for name in ("amount", "qty")]
    return _bound(measures=measures, dimensions=dimensions, grain=[],
                  from_tables=[MODEL_SLUG], select_star=True, raw_query="SELECT * FROM golden"), \
        _fact_db(dimensions=dimensions, measures=measures)


def _s_scalar_round():  # shape 20 — scalar wrapping aggregate
    return _pass("SELECT ROUND(SUM(amount), 2) AS r FROM golden")


def _s_distinct_on():  # shape 30 — DISTINCT ON
    return _pass(
        "SELECT DISTINCT ON (region) region, amount FROM golden ORDER BY region"
    )


# ---------------------------------------------------------------------------
# Aggregate-path scenarios  (rewrite_for_aggregate; all dialects).
# ---------------------------------------------------------------------------


def _a_avg_decomp():  # shape 3 — AVG = SUM/COUNT decomposition
    m = _meas("risk_score", default_agg="avg")
    d = _dim("country_code")
    agg = _aggregate(
        ["country_code"],
        [_agg_col("risk_score", "sum"), _agg_col("risk_score", "count")],
    )
    bq = _agg_bind(
        "SELECT country_code, AVG(risk_score) FROM golden GROUP BY country_code",
        [m], [d],
    )
    return bq, agg


def _a_avg_stored_coarser():  # shape 3b — stored avg col present, coarser grain (F-004-01)
    m = _meas("risk_score", default_agg="avg")
    d = _dim("country_code")
    agg = _aggregate(
        ["country_code", "event_type"],
        [
            _agg_col("risk_score", "avg"),
            _agg_col("risk_score", "sum"),
            _agg_col("risk_score", "count"),
        ],
    )
    bq = _agg_bind(
        "SELECT country_code, AVG(risk_score) FROM golden GROUP BY country_code",
        [m], [d],
    )
    return bq, agg


def _a_avg_stored_exact():  # shape 3c — stored avg col present, exact grain
    m = _meas("risk_score", default_agg="avg")
    d = _dim("country_code")
    agg = _aggregate(
        ["country_code"],
        [
            _agg_col("risk_score", "avg"),
            _agg_col("risk_score", "sum"),
            _agg_col("risk_score", "count"),
        ],
    )
    bq = _agg_bind(
        "SELECT country_code, AVG(risk_score) FROM golden GROUP BY country_code",
        [m], [d],
    )
    return bq, agg


def _a_reagg_coarser():  # shape 5 — re-aggregation at coarser grain
    m = _meas("amount", default_agg="sum")
    d = _dim("country_code")
    agg = _aggregate(
        ["country_code", "event_type"], [_agg_col("amount", "sum")],
    )
    bq = _agg_bind(
        "SELECT country_code, SUM(amount) FROM golden GROUP BY country_code",
        [m], [d],
    )
    return bq, agg


def _a_nonadditive_minmax():  # shape 21 — non-additive MIN at exact grain
    m = _meas("amount", default_agg="min")
    d = _dim("country_code")
    agg = _aggregate(["country_code"], [_agg_col("amount", "min")])
    bq = _agg_bind(
        "SELECT country_code, MIN(amount) FROM golden GROUP BY country_code",
        [m], [d],
    )
    return bq, agg


# ---------------------------------------------------------------------------
# Scenario registries.  Each value: (builder, dialects, shape_no).
# ---------------------------------------------------------------------------


SOURCE_SCENARIOS = {
    "group_by_sum": (_s_group_by_sum, ALL_DIALECTS, 1),
    "multi_agg": (_s_multi_agg, ALL_DIALECTS, 2),
    "count_star": (_s_count_star, ALL_DIALECTS, 4),
    "global_sum": (_s_global_sum, ALL_DIALECTS, 6),
    "distinct": (_s_distinct, ALL_DIALECTS, 16),
    "dim_only_group_by": (_s_dim_only_group_by, ALL_DIALECTS, None),
    "having": (_s_having, ALL_DIALECTS, 17),
    "order_limit": (_s_order_limit, ALL_DIALECTS, 19),
    "filter_eq": (_s_filter_eq, ALL_DIALECTS, None),
    "filter_between": (_s_filter_between, ALL_DIALECTS, None),
    # Tier-1 expansion (catalog #31-#36, #108).
    "filter_ops_a": (_s_filter_ops_a, ALL_DIALECTS, 31),
    "filter_ops_b": (_s_filter_ops_b, ALL_DIALECTS, 31),
    "join_basic": (_s_join_basic, ALL_DIALECTS, 33),
    "join_date_coercion": (_s_join_date_coercion, ALL_DIALECTS, 34),
    "uda_dimension": (_s_uda_dimension, ALL_DIALECTS, 35),
    "uda_measure": (_s_uda_measure, ALL_DIALECTS, 36),
    "filter_cast_coercion": (_s_filter_cast_coercion, ALL_DIALECTS, 108),
}

PASSTHROUGH_SCENARIOS = {
    "detail": (_s_detail, PG_ONLY, 7),
    "compound_ratio": (_s_compound_ratio, PG_ONLY, 8),
    "case_expr": (_s_case_expr, PG_ONLY, 9),
    "func_grain": (_s_func_grain, PG_ONLY, 10),
    "string_concat": (_s_string_concat, PG_ONLY, 11),
    "subquery": (_s_subquery, PG_ONLY, 12),
    "cte": (_s_cte, PG_ONLY, 13),
    "window": (_s_window, PG_ONLY, 14),
    "select_star": (_s_select_star, PG_BQ, 15),
    "scalar_round": (_s_scalar_round, PG_ONLY, 20),
    "distinct_on": (_s_distinct_on, PG_ONLY, 30),
}

# Source and passthrough share the same async driver (rewrite_for_source).
RENDER_SCENARIOS = {**SOURCE_SCENARIOS, **PASSTHROUGH_SCENARIOS}

AGGREGATE_SCENARIOS = {
    "avg_decomp": (_a_avg_decomp, ALL_DIALECTS, 3),
    "avg_stored_coarser": (_a_avg_stored_coarser, ALL_DIALECTS, 3),
    "avg_stored_exact": (_a_avg_stored_exact, ALL_DIALECTS, 3),
    "reagg_coarser": (_a_reagg_coarser, ALL_DIALECTS, 5),
    "nonadditive_minmax": (_a_nonadditive_minmax, ALL_DIALECTS, 21),
}


def _flatten(scenarios):
    return [(name, d) for name, (_, dialects, _no) in scenarios.items()
            for d in dialects]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _assert_self_parses(sql: str, dialect: str) -> None:
    """Self-parse invariant: rendered SQL must re-parse in its own dialect."""
    parsed = sqlglot.parse_one(sql, read=dialect)
    assert parsed is not None, f"Rendered SQL parsed to None ({dialect}): {sql}"


def _check_filter_terms(tree, query, dialect):
    # Some terms are redundant or contradictory. Compare whole conjuncts
    # with the request so negation matters, but order and quoting do not.
    requested = raw_query_statement(query).args["where"].this
    rendered = tree.args["where"].this.copy()
    assert isinstance(rendered, exp.And)
    table = tree.args["from_"].this
    assert isinstance(table, exp.Table) and (table.db, table.name) == ("demo", "sales")
    for column in list(rendered.find_all(exp.Column)):
        assert column.table in ("", table.alias_or_name)
        column.replace(exp.column(column.name))
    like = requested.find(exp.Like)
    if dialect == "tsql" and like is not None:
        # SQL Server uses a binary collation and a Unicode pattern.
        like.replace(sqlglot.parse_one(
            "CAST(region AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 LIKE N'E%'",
            read="tsql",
        ))
    assert Counter(rendered.flatten()) == Counter(requested.flatten())


def _check_result(tree, shape):
    if shape.startswith("avg_") or shape == "compound_ratio":
        # SQLite returns NULL even for unguarded division by zero.
        denominator = tree.find(exp.Div).right.unnest()
        assert isinstance(denominator, exp.Nullif) and denominator.expression.this == "0"
    if shape == "filter_ops_b":
        # The requested LIKE and IS NULL cannot both hold.
        assert tree.named_selects == ["region", "sum"]
        assert tree.find(exp.Sum).this.name == "amount"
        assert [col.name for col in tree.args["group"].expressions] == ["region"]
        return

    # Extra physical columns make a leaked wildcard observable. The same
    # keys deliberately map to different groups by country and calendar.
    sales = [
        ("EMEA", 120, 100, 1, "2024-01-15 12:00:00"),
        ("EMEA", -10, 1, 2, "2024-01-16 10:00:00"),
        ("APAC", 25, 5, 1, "2024-01-15 18:00:00"),
        ("X", 15, 101, 3, "2023-01-15 12:00:00"),
    ]
    grouped = [("EMEA", 110), ("APAC", 25), ("X", 15)]
    regions = [(r,) for r, _ in grouped]
    detail = [row[:3] for row in sales]
    average = [("A", 2.5), ("B", None)]
    expected = {
        "group_by_sum": ("region total", grouped),
        "multi_agg": ("min max", [(-10, 120)]),
        "count_star": ("count", [(5,)]),
        "global_sum": ("total", [(150,)]),
        "distinct": ("region", regions),
        "dim_only_group_by": ("region", regions),
        "having": ("region sum", [("EMEA", 110)]),
        "filter_eq": ("region sum", [("EMEA", 110)]),
        "filter_between": ("sum", [(135,)]),
        "filter_ops_a": ("region sum", [("EMEA", 120)]),
        "join_basic": ("country_name sum", [("East", 145), ("West", -10)]),
        "join_date_coercion": ("fiscal_period sum", [(7, 145), (8, -10)]),
        "uda_dimension": ("cohort sum", [("high", 120), ("low", 130)]),
        "uda_measure": ("region profit", [("EMEA", 9), ("APAC", 20), ("X", -86)]),
        "filter_cast_coercion": ("event_day sum", [("2024-01-15", 145)]),
        "detail": ("region amount qty", detail),
        "select_star": ("region amount qty", detail),
        "compound_ratio": ("ratio", [(150 / 207,)]),
        "case_expr": ("sign n", [("pos", 3), ("neg", 4)]),
        "func_grain": ("yr n", [(2024, 3), (2023, 1), (None, 1)]),
        "string_concat": ("label", [(f"{r}-{r}",) for r, *_ in sales]),
        "subquery": ("region", [(r,) for r, *_ in sales]),
        "cte": ("region", [(r,) for r, *_ in sales]),
        "window": ("region running", grouped + [("EMEA", 110)]),
        "avg_decomp": ("country_code risk_score", average),
        "avg_stored_exact": ("country_code risk_score", average),
        "avg_stored_coarser": ("country_code risk_score", [("A", 2.2), ("B", None)]),
        "reagg_coarser": ("country_code amount", [("A", 23), ("B", 7)]),
        "nonadditive_minmax": ("country_code amount", [("A", -4), ("B", 3)]),
    }
    stored = [("A", 5, 2, 10, -4), ("B", 0, 0, 7, 3)]
    if shape in ("avg_stored_coarser", "reagg_coarser"):
        stored.append(("A", 6, 3, 13, 1))
    if shape in ("count_star", "case_expr", "func_grain"):
        # COUNT(*) includes a row even when every projected input is NULL.
        sales.append((None, None, None, None, None))
    if shape == "case_expr":
        # Keep counts unequal so swapping the labels also fails.
        sales.extend([("APAC", 0, 6, 1, None), ("APAC", -1, 6, 1, None)])
    if shape == "uda_dimension":
        sales.append(("APAC", 100, 6, 1, None))
    if shape == "filter_between":
        sales.append(("APAC", 40, 0, 1, None))
    if shape == "having":
        sales.append(("APAC", 75, 6, 1, None))
    if shape == "filter_ops_a":
        sales.extend([("EMEA", 40, 101, 1, None), ("OTHER", 40, 6, 1, None)])
    if shape == "scalar_round":
        sales = [("EMEA", 1.236, 1, 1, None)] * 2
        expected[shape] = ("r", [(2.47,)])
    if shape == "order_limit":
        sales = [(str(i), i, 1, None, None) for i in range(25, 9, -1)]
        sales.append((None, 1, 1, None, None))
        expected[shape] = ("region sum", [(str(i), i) for i in range(15, 25)])
    if shape == "distinct_on":
        # No tie breaker was requested. Either representative is legal.
        expected[shape] = ("region amount", None)

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            ATTACH ':memory:' AS demo;
            CREATE TABLE demo.sales(region, amount, qty, country_id, event_ts, ts);
            CREATE TABLE demo.country(id, country_name, cal_date, fiscal_period);
            INSERT INTO demo.country VALUES
                (1, 'East', '2024-01-16', 8), (2, 'West', '2024-01-15', 7);
            ATTACH ':memory:' AS aggregates;
            CREATE TABLE aggregates.agg_golden(
                country_code, risk_score__sum, risk_score__count, amount__sum, amount__min);
            -- Unqualified reads must not fall through to attached schemas.
            CREATE TABLE main.sales AS SELECT * FROM demo.sales WHERE 0;
            CREATE TABLE main.country AS SELECT * FROM demo.country WHERE 0;
            CREATE TABLE main.agg_golden AS SELECT * FROM aggregates.agg_golden WHERE 0;
        """)
        db.executemany("INSERT INTO demo.sales VALUES (?, ?, ?, ?, ?, ?)",
                       [(*row, row[-1]) for row in sales])
        db.executemany("INSERT INTO aggregates.agg_golden VALUES (?, ?, ?, ?, ?)", stored)
        if shape == "func_grain":
            register_extract(db)
            adapt_extracts(tree)
        cursor = db.execute(tree.sql(dialect="sqlite"))
        rows = cursor.fetchall()
        columns, answers = expected[shape]
        assert [col[0] for col in cursor.description] == columns.split()
        if shape == "distinct_on":
            assert [region for region, _ in rows] == ["APAC", "EMEA", "X"]
            assert all(row in [s[:2] for s in sales] for row in rows)
        elif shape == "order_limit":
            assert rows == answers
        else:
            assert Counter(rows) == Counter(answers)


def _attach_deployed_shape(bq, db) -> None:
    """Pin the FakeDB's graph rows on the BoundQuery as the deployed snapshot.

    Bug-7981: a deployed model has no live-ORM graph fallback, so these render
    fixtures must supply the same rows as the pinned deployed snapshot.
    """
    from conftest import deployed_shape_from_rows

    bq.deployed_shape = deployed_shape_from_rows(
        tables=db.tables, columns=db.columns, joins=db.joins, udas=db.udas,
        measures=db.measures, dimensions=db.dimensions,
    )


def _common_assertions(sql: str, shape: str, dialect: str, query=None) -> None:
    assert isinstance(sql, str) and sql.strip()
    # Finding-1 negative invariant: the literal "(None)" must never leak.
    assert "(None)" not in sql, f"Literal (None) leaked into {shape}/{dialect}: {sql}"
    statements = sqlglot.parse(sql, read=dialect)
    assert len(statements) == 1 and isinstance(statements[0], exp.Select)
    if shape in ("filter_ops_a", "filter_ops_b"):
        _check_filter_terms(statements[0], query, dialect)
    _check_result(statements[0], shape)


# ---------------------------------------------------------------------------
# Parametrized result tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("shape,dialect", _flatten(RENDER_SCENARIOS))
async def test_render_results_source(shape, dialect):
    """Source + passthrough + SELECT * shapes via ``rewrite_for_source``."""
    bq, db = RENDER_SCENARIOS[shape][0]()
    _attach_deployed_shape(bq, db)
    sql = await rewrite_for_source(bq, db, target_dialect=dialect)
    _common_assertions(sql, shape, dialect, bq.logical_query)


@pytest.mark.asyncio
async def test_bug_8614_dimension_only_group_by_and_distinct_are_supported():
    """A single-table implicit-fact model keeps dimension-only query shapes.

    Bug-8614's deploy anchor rule must not become a projection rule: these are
    valid source-route queries even though ``risk_score_name`` is the only
    projected column.
    """
    dimension = _dim("risk_score_name", source_column_id=label_id("c-risk"))
    db = _single_implicit_fact_db(dimensions=[dimension])
    for query, expected in (
        ("SELECT risk_score_name FROM modely GROUP BY risk_score_name", "GROUP BY"),
        ("SELECT DISTINCT risk_score_name FROM modely", "DISTINCT"),
    ):
        bq = _bound(
            measures=[], dimensions=[dimension], grain=["risk_score_name"],
            raw_query=query,
            select_expressions=[
                _se("risk_score_name", classification="passthrough", inner_column="risk_score_name")
            ],
            has_distinct="DISTINCT" in query,
        )
        _attach_deployed_shape(bq, db)
        sql = await rewrite_for_source(bq, db, target_dialect="postgres")
        assert expected in sql.upper()
        assert "risk_score_name" in sql


@pytest.mark.parametrize("shape,dialect", _flatten(AGGREGATE_SCENARIOS))
def test_render_results_aggregate(shape, dialect):
    """Aggregate-routed shapes via ``rewrite_for_aggregate``."""
    bq, agg = AGGREGATE_SCENARIOS[shape][0]()
    sql = rewrite_for_aggregate(bq, agg, target_dialect=dialect)
    _common_assertions(sql, shape, dialect)


# ---------------------------------------------------------------------------
# Bug-6122 — HAVING references a SELECT alias
# ---------------------------------------------------------------------------


def _having_alias_bound():
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region], grain=["region"],
        having_raw="HAVING total > 100",
        raw_query=("SELECT region, SUM(amount) AS total FROM sales "
                   "GROUP BY region HAVING total > 100"),
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
            _se('SUM(amount) AS total', classification="analytical",
                agg_function="sum", inner_column="amount", alias="total"),
        ],
    )
    return bq, _fact_db(dimensions=[region], measures=[amount])


def _having_self_named_alias_bound():
    # Alias equal to the measure name, referenced BOTH bare and inside SUM.
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region], grain=["region"],
        having_raw="HAVING amount > 100 AND SUM(amount) < 500",
        raw_query=("SELECT region, SUM(amount) AS amount FROM sales "
                   "GROUP BY region HAVING amount > 100 AND SUM(amount) < 500"),
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
            _se('SUM(amount) AS amount', classification="analytical",
                agg_function="sum", inner_column="amount", alias="amount"),
        ],
    )
    return bq, _fact_db(dimensions=[region], measures=[amount])


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ALL_DIALECTS)
async def test_having_alias_expands_to_aggregate(dialect):
    """Bug-6122: a HAVING reference to a SELECT alias must render the underlying
    aggregate, not the quoted alias (PostgreSQL / SQL Server reject aliases in
    HAVING). The SELECT projection still carries the alias."""
    bq, db = _having_alias_bound()
    _attach_deployed_shape(bq, db)
    sql = await rewrite_for_source(bq, db, target_dialect=dialect)
    _assert_self_parses(sql, dialect)
    having = sql.upper().split("HAVING", 1)[1]
    assert "SUM(" in having, f"HAVING must contain the aggregate ({dialect}): {sql}"
    # The alias identifier must not appear as a HAVING operand.
    assert "TOTAL" not in having, (
        f"HAVING must not reference the SELECT alias ({dialect}): {sql}"
    )
    # The projection keeps the alias.
    assert "TOTAL" in sql.upper().split("HAVING", 1)[0]


@pytest.mark.asyncio
async def test_having_quoted_alias_with_space_expands():
    """Bug-6122 (LOW): a quoted alias containing a space must still strip its
    ``AS`` clause correctly so the HAVING inlines the aggregate, not a
    malformed expression carrying a stray ``AS``."""
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region], grain=["region"],
        having_raw='HAVING "my total" > 100',
        raw_query=('SELECT region, SUM(amount) AS "my total" FROM sales '
                   'GROUP BY region HAVING "my total" > 100'),
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
            _se('SUM(amount) AS "my total"', classification="analytical",
                agg_function="sum", inner_column="amount", alias="my total"),
        ],
    )
    db = _fact_db(dimensions=[region], measures=[amount])
    _attach_deployed_shape(bq, db)
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    _assert_self_parses(sql, "postgres")
    having = sql.split("HAVING", 1)[1]
    assert 'SUM("f"."amount") > 100' in having, f"alias not expanded: {sql}"
    assert " AS " not in having.upper(), f"stray AS leaked into HAVING: {sql}"


@pytest.mark.asyncio
async def test_having_self_named_alias_no_double_aggregate():
    """Bug-6122: when the alias equals the measure name, a bare HAVING
    reference expands to SUM(col) while an explicit HAVING SUM(col) stays a
    single SUM — never SUM(SUM(col))."""
    bq, db = _having_self_named_alias_bound()
    _attach_deployed_shape(bq, db)
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    _assert_self_parses(sql, "postgres")
    having = sql.split("HAVING", 1)[1]
    assert "SUM(SUM(" not in having.upper(), f"double aggregation leaked: {sql}"
    assert 'SUM("f"."amount") > 100' in having
    assert 'SUM("f"."amount") < 500' in having


@pytest.mark.asyncio
async def test_having_self_named_alias_nested_in_arithmetic_no_double_aggregate():
    """Bug-6122 (regression guard): a self-named alias column nested INSIDE
    arithmetic within an aggregate (``SUM(amount * 2)``) must NOT trigger alias
    expansion — the column has an AggFunc ancestor, so it stays a single
    ``SUM("f"."amount" * 2)`` and never becomes ``SUM(SUM("f"."amount") * 2)``.
    Guards against the ``node.parent``-only check that missed nested columns."""
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region], grain=["region"],
        having_raw="HAVING SUM(amount * 2) > 100",
        raw_query=("SELECT region, SUM(amount) AS amount FROM sales "
                   "GROUP BY region HAVING SUM(amount * 2) > 100"),
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
            _se('SUM(amount) AS amount', classification="analytical",
                agg_function="sum", inner_column="amount", alias="amount"),
        ],
    )
    db = _fact_db(dimensions=[region], measures=[amount])
    _attach_deployed_shape(bq, db)
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    _assert_self_parses(sql, "postgres")
    having = sql.split("HAVING", 1)[1]
    assert "SUM(SUM(" not in having.upper(), f"nested double aggregation: {sql}"
    assert 'SUM("f"."amount" * 2) > 100' in having, f"unexpected HAVING: {sql}"


# ---------------------------------------------------------------------------
# 30-shape coverage registry + completeness guard (anti-descoping).
# ---------------------------------------------------------------------------


# The order_limit scenario renders LIMIT, OFFSET *and* ORDER BY in one query,
# so it covers both catalog shapes 18 and 19.
COMBINED_RENDERED = {18: "order_limit (combined with shape 19)"}


def _rendered_shape_map() -> dict[int, str]:
    out: dict[int, str] = dict(COMBINED_RENDERED)
    for name, (_b, _d, no) in {**RENDER_SCENARIOS, **AGGREGATE_SCENARIOS}.items():
        if no is not None:
            out[no] = name
    return out


# Shapes covered by a dedicated subsystem suite (out of this harness's render
# scope by design) or a documented coverage gap.  Mapped here so the 1..30 set
# is provably complete and nothing is silently descoped.
SHAPE_COVERAGE_OWNED = {
    22: "pocket matcher — tests/test_pocket_matcher.py (feature-gated; catalog G-1)",
    23: "row security — tests/test_row_security_compiler.py + validate_security.py SR01-SR06",
    24: "persona gate — validate_security.py SP01-SP06 / SB01-SB04",
    25: "multi-source model — coverage gap G-2 (requires two source DBs)",
    26: "DAX-translated SQL — XMLA DAX translator (UAT batches; catalog G-3)",
    27: "calculated measure — tests/test_calculated_rewrite.py",
    28: "time-variant measure — tests/test_time_variant_source_dispatch.py",
    29: "semi-additive measure — tests/test_semi_additive.py",
}


CORE_CATALOG = set(range(1, 31))

# Tier-1 expansion shapes (catalog #31-#98) that this harness now renders as
# result cases.  #37 (invalid UDA)
# is verified by ``test_f37_invalid_uda_raises`` below.
EXPANSION_RENDERED = {31, 33, 34, 35, 36, 108}


def test_all_30_shapes_accounted_for():
    """Every core shape 1..30 in the catalog is either rendered here or
    explicitly owned by a named suite.  Fails loudly if a shape is dropped."""
    rendered = set(_rendered_shape_map())
    owned = set(SHAPE_COVERAGE_OWNED)
    core_rendered = {n for n in rendered if n in CORE_CATALOG}
    covered = core_rendered | owned
    missing = CORE_CATALOG - covered
    assert not missing, f"Shapes not accounted for: {sorted(missing)}"
    overlap = core_rendered & owned
    assert not overlap, f"Shapes double-classified (rendered + owned): {sorted(overlap)}"
    assert covered == CORE_CATALOG, f"Unexpected core shape ids: {sorted(covered)}"


def test_tier1_expansion_shapes_rendered():
    """The Tier-1 catalog-expansion shapes (#31, #33-#36, #108) are each
    rendered here, so the expansion is not silently descoped."""
    rendered = set(_rendered_shape_map())
    missing = EXPANSION_RENDERED - rendered
    assert not missing, f"Tier-1 expansion shapes not rendered: {sorted(missing)}"


# ---------------------------------------------------------------------------
# Finding-1 / Bug-917 regression — unresolved UDA must not emit "(None)".
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f1_unresolved_uda_no_none_literal():
    """A dimension whose UDA table is absent from the FROM clause has no
    resolvable physical mapping.  Before Bug-917 the ``_get_phys_expr`` path
    emitted the literal string ``(None)``; the Bug-917 fix removed that.

    Phase 2 (fail-loud, Findings 2 & 3) goes further: such an unresolved
    dimension must raise a clear ``SemanticBindingError`` naming the object
    rather than fall through to a bare-identifier fallback.  The diagnostic
    must never contain a ``None`` literal (Bug-917 spirit)."""
    # cohort's UDA points at a table id that does not exist -> the UDA
    # expression is never built -> the dimension has no physical mapping.
    cohort = _dim("cohort", user_defined_attribute_id=label_id("u-missing"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    orphan_uda = _uda(label_id("u-missing"), "cohort_bucket", label_id("t-absent"),
                      "CASE WHEN x THEN 'a' ELSE 'b' END")

    bq = _bound(
        measures=[amount], dimensions=[cohort], grain=[],
        raw_query="SELECT UPPER(cohort), SUM(amount) FROM sales",
        select_expressions=[
            _se("UPPER(cohort)", classification="passthrough"),
            _se('SUM(amount)', classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    db = _fact_db(dimensions=[cohort], measures=[amount], udas=[orphan_uda])

    with pytest.raises(SemanticBindingError, match="cohort") as excinfo:
        _attach_deployed_shape(bq, db)
        await _build_source_sql(bq, db, target_dialect="postgres")

    # Bug-917 spirit: the diagnostic must never leak a None literal.
    assert "(None)" not in str(excinfo.value)
    assert "None" not in str(excinfo.value)


# ---------------------------------------------------------------------------
# Finding-6 / Bug-919 regression — canonical select-item text is qualified.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f6_passthrough_uses_canonical_select_text():
    """A BigQuery query's canonical select item qualifies its source column."""
    region = _dim("region", source_column_id=label_id("c-region"))
    bq = _bound(
        measures=[], dimensions=[region], grain=[],
        input_dialect="bigquery",
        raw_query="SELECT `region` FROM sales",
        select_expressions=parse_sql_to_ir(
            "SELECT `region` FROM sales", MODEL_ID, input_dialect="bigquery",
        ).select_expressions,
    )
    db = _fact_db(dimensions=[region])

    _attach_deployed_shape(bq, db)
    sql = await _build_source_sql(bq, db, target_dialect="postgres")

    assert '"f"."region"' in sql, f"canonical select item not qualified: {sql}"
    _assert_self_parses(sql, "postgres")


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect,quote", [("bigquery", "`"), ("tsql", "[")])
async def test_quoted_composable_select_item_agrees_on_source_and_aggregate(dialect, quote):
    """Quoted client identifiers retain one meaning on both governed routes."""
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    qty = _meas("qty", source_column_id=label_id("c-qty"))
    def _query(input_dialect, marker):
        if marker == "[":
            left, right = "[", "]"
        else:
            left = right = marker
        text = f"SELECT SUM({left}amount{right}) + SUM({left}qty{right}) AS ratio FROM golden"
        parsed = parse_sql_to_ir(text, MODEL_ID, input_dialect=input_dialect)
        bound = _bound(
            measures=[amount, qty], dimensions=[], grain=[], raw_query=text,
            select_expressions=parsed.select_expressions,
            input_dialect=input_dialect,
        )
        bound.logical_query.requested_measures = parsed.requested_measures
        return bound

    expected = _query("postgres", '"')
    actual = _query(dialect, quote)
    assert actual.logical_query.select_expressions[0].raw_text == expected.logical_query.select_expressions[0].raw_text
    db = _fact_db(measures=[amount, qty])
    for bound in (expected, actual):
        _attach_deployed_shape(bound, db)
    source_expected = await _build_source_sql(expected, db, target_dialect="postgres")
    source_actual = await _build_source_sql(actual, db, target_dialect="postgres")
    assert source_actual == source_expected
    aggregate = _aggregate([], [_agg_col("amount", "sum"), _agg_col("qty", "sum")])
    aggregate_expected = rewrite_for_aggregate(expected, aggregate, target_dialect="postgres")
    aggregate_actual = rewrite_for_aggregate(actual, aggregate, target_dialect="postgres")
    assert aggregate_actual == aggregate_expected
    with sqlite3.connect(":memory:") as connection:
        connection.execute("ATTACH DATABASE ':memory:' AS demo")
        connection.execute("ATTACH DATABASE ':memory:' AS aggregates")
        connection.execute("CREATE TABLE demo.sales(region TEXT, amount INTEGER, qty INTEGER)")
        connection.executemany("INSERT INTO demo.sales VALUES (?, ?, ?)", [
            ("a", 10, 2), ("b", 20, 3),
        ])
        connection.execute('CREATE TABLE aggregates.agg_golden("amount__sum" INTEGER, "qty__sum" INTEGER)')
        connection.execute("INSERT INTO aggregates.agg_golden VALUES (30, 5)")
        assert connection.execute(source_actual).fetchall() == [(35,)]
        assert connection.execute(aggregate_actual).fetchall() == [(35,)]


@pytest.mark.parametrize(
    ("kind", "grain_unit"),
    [("pct_change", "day"), ("cagr", "year")],
)
@pytest.mark.parametrize("report_date", ["ship", "order"])
@pytest.mark.asyncio
async def test_source_route_orders_a_variant_by_its_base_measures_default_date(
    kind: str,
    grain_unit: str,
    report_date: str,
) -> None:
    """Bug-8293 / Bug-10950: one date authority on the source route.

    The variant's date is its base measure's default date dimension
    (``ship_date``), read from the base, not from the variant's own copy, the
    hierarchy-derived ``resolved_date_col_id`` or the report. Grouped by a
    period of that date its periods are read from that date. Grouped only by a period of
    another date (``order_date``) the variant has no period to be calculated
    for: it is refused, not silently ordered by the report's date. The CTAS
    and admission tests refuse the same mismatch on the aggregate route.

    Test escape: source, build and admission each reimplemented anchor-field
    precedence, and the source route fell back to the report's date. Guard:
    this real source render plus the build/admission tests consume the shared
    authority. Tier: T3.
    """
    from src.ir.logical_query import MeasureUndefinedAtGrainError

    grain_name = f"{report_date}_{grain_unit}"
    report_dim = _dim(
        grain_name, source_column_id=label_id(f"c-{report_date}-date"), is_time_dim=True,
    )
    report_dim.time_grain = grain_unit
    base = _meas("sales", source_column_id=label_id("c-amount"))
    base.date_dimension_column_id = label_id("c-ship-date")
    variant = _meas(f"sales_{kind}")
    variant.variant_kind = kind
    variant.variant_of_measure_id = base.id
    variant.variant_n = 1
    # Stale copies on the variant row are not read.
    variant.resolved_date_col_id = label_id("c-order-date")
    variant.date_dimension_column_id = label_id("c-order-date")
    bound = _bound(
        measures=[variant], dimensions=[report_dim], grain=[grain_name],
        raw_query=(
            f"SELECT {grain_name}, SUM({variant.name}) FROM sales "
            f"GROUP BY {grain_name}"
        ),
        select_expressions=[
            _se(
                grain_name, classification="passthrough",
                inner_column=grain_name,
            ),
            _se(
                f"SUM({variant.name})", classification="analytical",
                agg_function="sum", inner_column=variant.name,
            ),
        ],
    )
    fact = _tbl(label_id("t-fact"), "demo.sales", "f")
    db = FakeDB(
        tables=[fact],
        columns=[
            _col(label_id("c-amount"), label_id("t-fact"), "amount", data_type="numeric"),
            _col(label_id("c-order-date"), label_id("t-fact"), "order_date", data_type="date"),
            _col(label_id("c-ship-date"), label_id("t-fact"), "ship_date", data_type="date"),
        ],
        measures=[variant, base],
        dimensions=[report_dim],
    )
    _attach_deployed_shape(bound, db)
    # The ship calendar: the report's field is its one level, with its unit.
    bound.deployed_shape.hierarchy_rows = [{
        "id": label_id("h-ship"), "name": "Ship calendar", "dimension_kind": "time",
        "date_config": {"source_attribute_id": label_id("c-ship-date"),
                        "source_attribute_source": "physical_column"},
        "levels": [{"id": label_id("l-ship"), "ordinal": 0, "name": grain_unit,
                    "time_unit": grain_unit, "key_attribute_id": label_id("c-ship-date"),
                    "key_attribute_source": "physical_column"}],
    }]

    if report_date == "order":
        with pytest.raises(MeasureUndefinedAtGrainError, match="independent time cohort"):
            await _build_source_sql(bound, db, target_dialect="postgres")
        return
    sql = await _build_source_sql(bound, db, target_dialect="postgres")

    # Bug-11016: the periods are the members the model's rows give the ship
    # date; the order date is read nowhere in the statement.
    assert '"f"."ship_date"' in sql
    assert "order_date" not in sql
    _assert_self_parses(sql, "postgres")


# ---------------------------------------------------------------------------
# Catalog #37 regression — an invalid UDA must fail loud (named diagnostic),
# never emit raw None / a semantic-name fallback / silently wrong SQL.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f37_invalid_uda_raises():
    """A UDA whose ``validated`` flag is False must raise a clear ValueError
    naming the attribute, rather than rendering a fallback expression."""
    cohort = _dim("cohort", user_defined_attribute_id=label_id("u-bad"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bad_uda = _uda(label_id("u-bad"), "cohort_bucket", label_id("t-fact"),
                   "CASE WHEN amount > THEN 'a' END",
                   validated=False, validation_error="syntax error near THEN")
    bq = _bound(
        measures=[amount], dimensions=[cohort], grain=["cohort"],
        raw_query="SELECT cohort, SUM(amount) FROM sales GROUP BY cohort",
        select_expressions=[
            _se('cohort', classification="passthrough", inner_column="cohort"),
            _se('SUM(amount)', classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    db = _fact_db(dimensions=[cohort], measures=[amount], udas=[bad_uda])

    with pytest.raises(ValueError, match="cohort_bucket"):
        _attach_deployed_shape(bq, db)
        await _build_source_sql(bq, db, target_dialect="postgres")


# ---------------------------------------------------------------------------
# Phase 2 fail-loud (Findings 2 & 3) — unresolved logical->physical mappings
# must raise a clear, object-naming error rather than emit a bare identifier,
# silently drop the field, or fall back to the raw (semantic) query.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_unresolved_dimension_raises():
    """A dimension with no source column, no calc expression and no UDA has no
    physical mapping.  Phase 2 must raise ``SemanticBindingError`` naming the
    dimension instead of emitting a bare identifier (old Bug-893 fallback)."""
    cohort = _dim("cohort")  # no source_column_id / calc / UDA
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[cohort], grain=["cohort"],
        raw_query="SELECT cohort, SUM(amount) FROM sales GROUP BY cohort",
        select_expressions=[
            _se('cohort', classification="passthrough", inner_column="cohort"),
            _se('SUM(amount)', classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    db = _fact_db(dimensions=[cohort], measures=[amount])

    with pytest.raises(SemanticBindingError, match="cohort"):
        _attach_deployed_shape(bq, db)
        await _build_source_sql(bq, db, target_dialect="postgres")


@pytest.mark.asyncio
async def test_p2_unresolved_measure_raises():
    """A plain measure with no source column and no UDA has no physical
    mapping.  Phase 2 must raise ``SemanticBindingError`` naming the measure
    instead of silently dropping it from the SELECT list (measure twin of the
    Finding 2 dimension fallback)."""
    region = _dim("region", source_column_id=label_id("c-region"))
    score = _meas("score")  # no source_column_id / UDA
    bq = _bound(
        measures=[score], dimensions=[region], grain=["region"],
        raw_query="SELECT region, SUM(score) FROM sales GROUP BY region",
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
            _se('SUM(score)', classification="analytical", agg_function="sum",
                inner_column="score"),
        ],
    )
    db = _fact_db(dimensions=[region], measures=[score])

    with pytest.raises(SemanticBindingError, match="score"):
        _attach_deployed_shape(bq, db)
        await _build_source_sql(bq, db, target_dialect="postgres")


# ---------------------------------------------------------------------------
# H15 / F-003-01 — raw ORDER BY preservation in the semantic source rewrite.
#
# When the parser flags has_unresolvable_order (an expression sort key), the
# rewriter must reconstruct the FULL raw ORDER BY (mapping semantic names to
# physical columns), NOT emit a phantom bare-column sort.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f_order_by_expression_preserved_not_phantom():
    """``ORDER BY LOWER(region) DESC`` must render the LOWER() expression over
    the physical column, never a bare ``"f"."region" DESC`` phantom sort."""
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region], grain=["region"],
        order_by=[],  # parser cleared it
        has_unresolvable_order=True,
        raw_query=(
            "SELECT region, SUM(amount) FROM modelx GROUP BY region "
            "ORDER BY LOWER(region) DESC"
        ),
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
            _se('SUM(amount)', classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    db = _fact_db(dimensions=[region], measures=[amount])

    _attach_deployed_shape(bq, db)
    sql = await _build_source_sql(bq, db, target_dialect="postgres")

    upper = sql.upper()
    assert "ORDER BY" in upper
    assert "LOWER(" in upper, f"expression sort key dropped: {sql}"
    # The physical column must appear inside the LOWER() call — not as a bare
    # standalone ORDER BY column.
    assert '"f"."region"' in sql or '"region"' in sql
    order_clause = sql[upper.index("ORDER BY"):]
    assert "LOWER(" in order_clause.upper()
    _assert_self_parses(sql, "postgres")


@pytest.mark.asyncio
async def test_f_order_by_ratio_expression_preserved_with_limit():
    """``ORDER BY SUM(amount)/COUNT(*) DESC LIMIT 5`` must keep the ratio sort
    (so the top-5 are the right rows), not collapse to ``amount DESC``."""
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region], grain=["region"],
        order_by=[], has_unresolvable_order=True, limit=5,
        raw_query=(
            "SELECT region, SUM(amount) FROM modelx GROUP BY region "
            "ORDER BY SUM(amount) / COUNT(*) DESC LIMIT 5"
        ),
        select_expressions=[
            _se('region', classification="passthrough", inner_column="region"),
            _se('SUM(amount)', classification="analytical", agg_function="sum",
                inner_column="amount"),
        ],
    )
    db = _fact_db(dimensions=[region], measures=[amount])

    _attach_deployed_shape(bq, db)
    sql = await _build_source_sql(bq, db, target_dialect="postgres")

    upper = sql.upper()
    order_clause = sql[upper.index("ORDER BY"):]
    assert "SUM(" in order_clause.upper() and "COUNT(" in order_clause.upper(), (
        f"ratio sort key not preserved: {sql}"
    )
    assert "LIMIT 5" in upper
    _assert_self_parses(sql, "postgres")


# ---------------------------------------------------------------------------
# Bug-1605 — persona-narrowed SELECT * with an EXPRESSION ORDER BY + LIMIT.
#
# ``_build_persona_star_sql`` previously dropped the unresolvable ORDER BY but
# kept the LIMIT unconditionally — returning an ARBITRARY top-N (a silent wrong
# result). The round-2 fix reconstructs the raw ORDER BY over the persona-allowed
# physical columns when EVERY referenced column is allowed (correct top-N), and
# otherwise suppresses the LIMIT so the result is never a silently-wrong top-N
# and never leaks a non-visible column.
# ---------------------------------------------------------------------------


def _persona_bound(*, dimensions, measures, raw_query, limit=None, offset=None):
    """Build a persona-narrowed ``SELECT *`` BoundQuery flagged
    ``has_unresolvable_order`` (an expression sort the parser could not
    represent as a bare column)."""
    bq = _bound(
        measures=list(measures), dimensions=list(dimensions),
        grain=[],
        order_by=[], has_unresolvable_order=True,
        limit=limit, offset=offset,
        select_star=True,
        raw_query=raw_query,
    )
    bq.persona_narrowed_star = True
    return bq


@pytest.mark.asyncio
async def test_persona_star_expr_order_allowed_cols_preserves_topn():
    """Persona-narrowed ``SELECT * ... ORDER BY LOWER(region) DESC LIMIT 5``
    where ``region`` IS persona-allowed: the LOWER() sort must be reconstructed
    over the physical column AND the LIMIT preserved (correct top-5)."""
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _persona_bound(
        dimensions=[region], measures=[amount], limit=5,
        raw_query=(
            "SELECT * FROM modelx ORDER BY LOWER(region) DESC LIMIT 5"
        ),
    )
    db = _fact_db(dimensions=[region], measures=[amount])

    _attach_deployed_shape(bq, db)
    sql = await _build_persona_star_sql(bq, db, "postgresql", "postgres")

    upper = sql.upper()
    assert "ORDER BY" in upper, f"expression sort dropped: {sql}"
    assert "LOWER(" in upper, f"expression sort key not preserved: {sql}"
    # The physical column appears inside the LOWER() call, not as a bare sort.
    assert '"region"' in sql
    # The LIMIT is correct now that the sort is honoured — it is the top-5.
    assert "LIMIT 5" in upper, f"LIMIT dropped despite a valid sort: {sql}"
    _assert_self_parses(sql, "postgres")


@pytest.mark.asyncio
async def test_persona_star_expr_order_excluded_col_refuses_limit():
    """Persona-narrowed ``SELECT * ... ORDER BY LOWER(secret_code) DESC LIMIT 5``
    where ``secret_code`` is NOT persona-allowed (not in the resolved
    projection): a renderer-only query refuses rather than changing its sort
    or page. Governed execution rejects this reference during persona binding."""
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _persona_bound(
        dimensions=[region], measures=[amount], limit=5,
        raw_query=(
            "SELECT * FROM modelx ORDER BY LOWER(secret_code) DESC LIMIT 5"
        ),
    )
    db = _fact_db(dimensions=[region], measures=[amount])

    _attach_deployed_shape(bq, db)
    with pytest.raises(SemanticBindingError, match="Cannot render bound SELECT"):
        await _build_persona_star_sql(bq, db, "postgresql", "postgres")


@pytest.mark.asyncio
async def test_persona_star_expr_order_excluded_col_refuses_offset():
    """An unrenderable sort with LIMIT/OFFSET refuses the whole query."""
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _persona_bound(
        dimensions=[region], measures=[amount], limit=5, offset=10,
        raw_query=(
            "SELECT * FROM modelx ORDER BY LOWER(secret_code) DESC LIMIT 5 OFFSET 10"
        ),
    )
    db = _fact_db(dimensions=[region], measures=[amount])

    _attach_deployed_shape(bq, db)
    with pytest.raises(SemanticBindingError, match="Cannot render bound SELECT"):
        await _build_persona_star_sql(bq, db, "postgresql", "postgres")


# ---------------------------------------------------------------------------
# Bug-4467 (AKA Bug-809): a persona/CLS-narrowed SELECT * with a WHERE / GROUP
# BY / ORDER BY on a JOINED-DIMENSION column previously fell back to a raw
# SELECT * via _substitute_table_names — which READS every physical column from
# the source (including the hidden/restricted ones the narrowing removed). The
# fix emits an EXPLICIT allowed-column projection spanning the base + joined
# relations, and rejects (403) when a clause references a non-allowed column.
# ---------------------------------------------------------------------------


def _persona_star_join_db(*, population_defining=False):
    """Fact ``demo.sales`` (alias 'f') joined to dim ``demo.country`` (alias
    'd') on ``country_id = id``. The fact carries a HIDDEN ``secret_code``
    column that the persona narrowing removed — it must NEVER appear in the
    rendered SQL."""
    fact = _tbl(label_id("t-fact"), "demo.sales", "f", table_type="fact")
    dimt = _tbl(label_id("t-dim"), "demo.country", "d", table_type="dimension")
    cols = [
        _col(label_id("c-region"), label_id("t-fact"), "region"),
        _col(label_id("c-amount"), label_id("t-fact"), "amount", data_type="numeric"),
        _col(label_id("c-secret"), label_id("t-fact"), "secret_code"),          # hidden / restricted
        _col(label_id("c-fkey"), label_id("t-fact"), "country_id", data_type="integer"),
        _col(label_id("c-dkey"), label_id("t-dim"), "id", data_type="integer"),
        _col(label_id("c-cname"), label_id("t-dim"), "country_name"),
    ]
    join = types.SimpleNamespace(
        id=label_id("j-1"), model_id=MODEL_ID,
        left_table_id=label_id("t-fact"), left_column_id=label_id("c-fkey"),
        right_table_id=label_id("t-dim"), right_column_id=label_id("c-dkey"),
        join_type="inner",
        population_participation=(
            "population_defining" if population_defining else "enrichment_only"
        ),
    )
    return FakeDB(tables=[fact, dimt], columns=cols, joins=[join])


def _persona_star_bound(*, dimensions, measures, raw_query, grain=None,
                        filters=None, order_by=None, limit=None,
                        has_unresolvable_order=False):
    bq = _bound(
        measures=list(measures), dimensions=list(dimensions),
        grain=grain if grain is not None else [],
        filters=filters or [], order_by=order_by or [],
        limit=limit, select_star=True, raw_query=raw_query,
        has_unresolvable_order=has_unresolvable_order,
    )
    bq.persona_narrowed_star = True
    return bq


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed_names", [
    ["renamed_amount", "amount"],
    ["amount", "renamed_amount"],
    ["renamed_amount"],
])
async def test_persona_star_preserves_allowed_aliases_of_the_same_source_column(allowed_names):
    """A pocket's row projection must retain every allowed semantic output.

    Sharing a source column does not make two model fields interchangeable,
    and it must not introduce an alias absent from the bound persona surface.
    """
    region = _dim("region", source_column_id=label_id("c-region"))
    measures = [_meas(name, source_column_id=label_id("c-amount")) for name in allowed_names]
    bq = _persona_star_bound(
        dimensions=[region], measures=measures, raw_query="SELECT * FROM golden",
    )
    db = _fact_db(dimensions=[region], measures=measures)
    db.columns.append(_col(label_id("c-secret"), label_id("t-fact"), "secret_code"))
    _attach_deployed_shape(bq, db)
    sql = await _build_persona_star_sql(bq, db, "postgresql", "postgres")

    with sqlite3.connect(":memory:") as connection:
        connection.execute("ATTACH DATABASE ':memory:' AS demo")
        connection.execute("CREATE TABLE demo.sales(region TEXT, amount NUMERIC, secret_code TEXT)")
        source_rows = [("FR", 10, "hidden"), ("GB", None, "hidden"), ("US", 30, "hidden")]
        connection.executemany("INSERT INTO demo.sales VALUES (?, ?, ?)", source_rows)
        cursor = connection.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0])
        assert [column[0] for column in cursor.description] == ["region", *allowed_names]
        assert cursor.fetchall() == [
            (region_value, *([amount] * len(allowed_names)))
            for region_value, amount, _ in source_rows
        ]


@pytest.mark.asyncio
async def test_persona_star_where_on_joined_dim_explicit_projection():
    """WHERE on a persona-allowed JOINED-DIMENSION column: must emit an
    explicit allowed-column projection with the JOIN — NOT a raw SELECT * —
    and the hidden fact column must never appear."""
    region = _dim("region", source_column_id=label_id("c-region"))
    country = _dim("country_name", source_column_id=label_id("c-cname"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _persona_star_bound(
        dimensions=[region, country], measures=[amount],
        filters=[LogicalFilter("country_name", "eq", "France")],
        raw_query="SELECT * FROM modelx WHERE country_name = 'France'",
    )
    db = _persona_star_join_db()

    _attach_deployed_shape(bq, db)
    sql = await _build_persona_star_sql(bq, db, "postgresql", "postgres")
    upper = sql.upper()

    assert "SELECT *" not in upper, f"raw star fallback fired: {sql}"
    assert "SECRET_CODE" not in upper, f"hidden column leaked/read: {sql}"
    assert "JOIN" in upper, f"joined-dim column not joined: {sql}"
    # The allowed joined-dim column appears, explicitly qualified.
    assert '"country_name"' in sql, f"allowed joined column missing: {sql}"
    assert '"region"' in sql
    assert "FRANCE" in upper, f"WHERE on joined dim dropped: {sql}"
    _assert_self_parses(sql, "postgres")


@pytest.mark.asyncio
async def test_persona_star_refuses_filter_without_physical_mapping():
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bound = _persona_star_bound(
        dimensions=[region], measures=[amount],
        filters=[LogicalFilter("unjoined_region", "eq", "restricted")],
        raw_query="SELECT * FROM golden",
    )
    db = _persona_star_join_db()
    # A disconnected dimension has a real bound identity. A base-table
    # physical name collision must never stand in for it.
    unjoined = _dim("unjoined_region", source_column_id=label_id("c-unjoined"))
    bound.resolved_filter_dimensions_by_name = {unjoined.name: unjoined}
    db.tables.append(_tbl(label_id("t-unjoined"), "demo.unjoined", "u", table_type="dimension"))
    db.columns.append(_col(label_id("c-unjoined"), label_id("t-unjoined"), "unjoined_region"))
    next(col for col in db.columns if col.id == label_id("c-region")).column_name = "unjoined_region"
    _attach_deployed_shape(bound, db)

    with pytest.raises(SemanticBindingError) as error:
        await _build_persona_star_sql(bound, db, "postgresql", "postgres")
    from src.rewrite.source_sql import STAR_SPANS_UNJOINED_TABLES
    assert error.value.reason == STAR_SPANS_UNJOINED_TABLES


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_name, source_column_id, expected_join", [
    ("Country ID", "c-fkey", False),
    ("country_name", "c-cname", True),
])
async def test_persona_star_filter_only_dimension_uses_its_bound_column(
    filter_name, source_column_id, expected_join,
):
    """Bug-13296: a curation-hidden filter key remains usable without entering SELECT *."""
    region = _dim("region", source_column_id=label_id("c-region"))
    filter_dimension = _dim(filter_name, source_column_id=label_id(source_column_id))
    bound = _persona_star_bound(
        dimensions=[region], measures=[],
        filters=[LogicalFilter(
            filter_name, "eq", "Spain" if expected_join else 1,
            mandatory=not expected_join,
        )],
        raw_query=(f"SELECT * FROM golden WHERE {filter_name} = 'Spain'"
                   if expected_join else "SELECT * FROM golden"),
    )
    bound.resolved_filter_dimensions_by_name = {filter_name: filter_dimension}
    db = _persona_star_join_db()
    _attach_deployed_shape(bound, db)

    sql = await _build_persona_star_sql(bound, db, "postgresql", "postgres")
    select_clause = sql.split(" FROM ", 1)[0]
    assert filter_name not in select_clause
    assert (" JOIN " in sql) is expected_join
    expected_column = '"d"."country_name"' if expected_join else '"f"."country_id"'
    assert expected_column in sql

    with sqlite3.connect(":memory:") as connection:
        connection.execute("ATTACH DATABASE ':memory:' AS demo")
        connection.execute("CREATE TABLE demo.sales(region TEXT, amount NUMERIC, secret_code TEXT, country_id INTEGER)")
        connection.execute("CREATE TABLE demo.country(id INTEGER, country_name TEXT)")
        connection.executemany("INSERT INTO demo.sales VALUES (?, ?, ?, ?)", [
            ("included", 10, "private", 1), ("excluded", 20, "private", 2),
        ])
        connection.execute("INSERT INTO demo.country VALUES (1, 'Spain')")
        assert connection.execute(sql).fetchall() == [("included",)]


@pytest.mark.asyncio
async def test_persona_star_group_by_joined_dim_explicit_projection():
    """GROUP BY on a persona-allowed joined-dimension column: explicit
    projection with the join, no raw SELECT *, no hidden column."""
    country = _dim("country_name", source_column_id=label_id("c-cname"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _persona_star_bound(
        dimensions=[country], measures=[amount], grain=["country_name"],
        raw_query="SELECT * FROM modelx GROUP BY country_name",
    )
    db = _persona_star_join_db()

    _attach_deployed_shape(bq, db)
    sql = await _build_persona_star_sql(bq, db, "postgresql", "postgres")
    upper = sql.upper()

    assert "SELECT *" not in upper, f"raw star fallback fired: {sql}"
    assert "SECRET_CODE" not in upper, f"hidden column leaked/read: {sql}"
    assert "GROUP BY" in upper, f"GROUP BY dropped: {sql}"
    assert '"country_name"' in sql
    _assert_self_parses(sql, "postgres")


@pytest.mark.asyncio
async def test_persona_star_order_by_joined_dim_explicit_projection():
    """ORDER BY on a persona-allowed joined-dimension column: explicit
    projection, no raw SELECT *, no hidden column."""
    region = _dim("region", source_column_id=label_id("c-region"))
    country = _dim("country_name", source_column_id=label_id("c-cname"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _persona_star_bound(
        dimensions=[region, country], measures=[amount],
        order_by=[("country_name", "ASC")], limit=10,
        raw_query="SELECT * FROM modelx ORDER BY country_name LIMIT 10",
    )
    db = _persona_star_join_db()

    _attach_deployed_shape(bq, db)
    sql = await _build_persona_star_sql(bq, db, "postgresql", "postgres")
    upper = sql.upper()

    assert "SELECT *" not in upper, f"raw star fallback fired: {sql}"
    assert "SECRET_CODE" not in upper, f"hidden column leaked/read: {sql}"
    assert "ORDER BY" in upper and '"country_name"' in sql
    assert "LIMIT 10" in upper
    _assert_self_parses(sql, "postgres")


@pytest.mark.asyncio
async def test_cls_star_where_on_joined_dim_explicit_projection():
    """CLS narrowing (F-008-05) reuses _build_persona_star_sql, so it inherits
    the same fix: a CLS-narrowed SELECT * with a WHERE on an allowed joined
    column emits an explicit projection, never a raw SELECT *, and the
    restricted fact column is never read."""
    region = _dim("region", source_column_id=label_id("c-region"))
    country = _dim("country_name", source_column_id=label_id("c-cname"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    # CLS path sets persona_narrowed_star=True after dropping restricted
    # columns from the resolved lists — identical entry contract.
    bq = _persona_star_bound(
        dimensions=[region, country], measures=[amount],
        filters=[LogicalFilter("country_name", "eq", "Spain")],
        raw_query="SELECT * FROM modelx WHERE country_name = 'Spain'",
    )
    db = _persona_star_join_db()

    _attach_deployed_shape(bq, db)
    sql = await _build_persona_star_sql(bq, db, "postgresql", "postgres")
    upper = sql.upper()

    assert "SELECT *" not in upper, f"raw star fallback fired: {sql}"
    assert "SECRET_CODE" not in upper, f"restricted column leaked/read: {sql}"
    assert "JOIN" in upper and '"country_name"' in sql
    assert "SPAIN" in upper
    _assert_self_parses(sql, "postgres")


@pytest.mark.asyncio
async def test_persona_star_where_without_bound_identity_fails_closed():
    """The renderer refuses an invalid bound filter; the persona gate owns 403."""

    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _persona_star_bound(
        dimensions=[region], measures=[amount],
        filters=[LogicalFilter("secret_code", "eq", "X")],
        raw_query="SELECT * FROM modelx WHERE secret_code = 'X'",
    )
    db = _persona_star_join_db()

    with pytest.raises(SemanticBindingError) as exc:
        _attach_deployed_shape(bq, db)
        await _build_persona_star_sql(bq, db, "postgresql", "postgres")
    from src.rewrite.source_sql import STAR_SPANS_UNJOINED_TABLES
    assert exc.value.reason == STAR_SPANS_UNJOINED_TABLES


@pytest.mark.asyncio
async def test_persona_star_no_projectable_column_fails_closed():
    """Missing physical mapping cannot produce a raw SELECT * (Bug-4467/809)."""

    # A dimension whose source column is not present in the model graph —
    # nothing projectable remains.
    orphan = _dim("ghost", source_column_id=label_id("c-missing"))
    bq = _persona_star_bound(
        dimensions=[orphan], measures=[],
        raw_query="SELECT * FROM modelx",
    )
    db = _persona_star_join_db()

    with pytest.raises(SemanticBindingError, match="unresolved 'projection'"):
        _attach_deployed_shape(bq, db)
        await _build_persona_star_sql(bq, db, "postgresql", "postgres")


@pytest.mark.asyncio
async def test_non_narrowed_star_uses_the_bound_projection():
    """An unrestricted star has the same deployed field authority as a persona."""
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region], grain=[],
        select_star=True,
        raw_query="SELECT * FROM golden",
    )
    # No persona narrowing.
    assert getattr(bq, "persona_narrowed_star", False) is False
    db = _persona_star_join_db()

    _attach_deployed_shape(bq, db)
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    tree = sqlglot.parse_one(sql, read="postgres")
    assert [item.alias_or_name for item in tree.expressions] == ["region", "amount"]
    assert not tree.find(exp.Star)
    _assert_self_parses(sql, "postgres")


@pytest.mark.asyncio
async def test_bug_l3_ch_001_unrestricted_star_keeps_population_join():
    """SELECT * must exclude dangling fact rows under a mandatory INNER edge."""
    bq = _bound(
        measures=[], dimensions=[_dim("region", source_column_id=label_id("c-region"))],
        grain=[], from_tables=[MODEL_SLUG],
        select_star=True, raw_query="SELECT * FROM golden",
    )
    db = _persona_star_join_db(population_defining=True)
    db.dimensions = list(bq.resolved_dimensions)
    db.measures = list(bq.resolved_measures)
    bq.model.deployed_version_id = "v-population-star"
    _attach_deployed_shape(bq, db)
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    assert "INNER JOIN" in sql.upper()
    assert '"demo"."country"' in sql
    assert bq.source_evidence.join_ids == [str(label_id("j-1"))]
    _assert_self_parses(sql, "postgres")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_query",
    [
        "SELECT * FROM golden",
        "SELECT golden.* FROM golden",
        "SELECT g.* FROM golden AS g",
    ],
)
async def test_bug_l3_fg_b01_unrestricted_population_star_preserves_base_schema(
    raw_query,
):
    """A population join must not widen an unrestricted star projection."""
    bq = _bound(
        measures=[_meas("amount", source_column_id=label_id("c-amount"))],
        dimensions=[_dim(name, source_column_id=column) for name, column in
                    [("region", label_id("c-region")), ("secret_code", label_id("c-secret")), ("country_id", label_id("c-fkey"))]],
        grain=[], from_tables=[MODEL_SLUG],
        select_star=True, raw_query=raw_query,
    )
    db = _persona_star_join_db(population_defining=True)
    db.dimensions = list(bq.resolved_dimensions)
    db.measures = list(bq.resolved_measures)
    bq.model.deployed_version_id = "v-population-star-schema"
    _attach_deployed_shape(bq, db)

    sql = await rewrite_for_source(bq, db, target_dialect="postgres")

    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("ATTACH DATABASE ':memory:' AS demo")
        connection.execute(
            "CREATE TABLE demo.sales "
            "(region TEXT, amount NUMERIC, secret_code TEXT, country_id INTEGER)"
        )
        connection.execute(
            "CREATE TABLE demo.country (id INTEGER, country_name TEXT)"
        )
        connection.executemany(
            "INSERT INTO demo.sales VALUES (?, ?, ?, ?)",
            [("EU", 10, "S1", 1), ("NA", 20, "S2", 99)],
        )
        connection.execute("INSERT INTO demo.country VALUES (1, 'Spain')")
        cursor = connection.execute(sql)
        assert [column[0] for column in cursor.description] == [
            "region", "secret_code", "country_id", "amount",
        ]
        assert cursor.fetchall() == [("EU", "S1", 1, 10)]
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_bug_l3_ch_001_persona_fact_only_star_keeps_population_join():
    """CLS narrowing must not turn a mandatory population join into base-only."""
    region = _dim("region", source_column_id=label_id("c-region"))
    bq = _persona_star_bound(
        dimensions=[region], measures=[], raw_query="SELECT * FROM golden",
    )
    bq.model.deployed_version_id = "v-population-persona-star"
    db = _persona_star_join_db(population_defining=True)
    _attach_deployed_shape(bq, db)
    sql = await _build_persona_star_sql(bq, db, "postgresql", "postgres")
    assert "SELECT *" not in sql.upper()
    assert "INNER JOIN" in sql.upper()
    assert '"demo"."country"' in sql
    assert bq.source_evidence.join_ids == [str(label_id("j-1"))]
    _assert_self_parses(sql, "postgres")


def _grouped_render_with_unshown_measure(clause):
    """The existing render-local augmentation shape, without importing main code."""
    from dataclasses import replace

    region = _dim("region", source_column_id=label_id("c-cname"))
    revenue = _meas("revenue", source_column_id=label_id("c-amount"))
    profit = _meas("profit", source_column_id=label_id("c-profit"))
    raw = "SELECT region, SUM(revenue) FROM golden GROUP BY region " + clause
    original = _bound(measures=[revenue], dimensions=[region], raw_query=raw)
    original.logical_query = parse_sql_to_ir(raw, MODEL_ID)
    db = _persona_star_join_db()
    db.columns.append(_col(label_id("c-profit"), label_id("t-fact"), "profit", "numeric"))
    db.measures, db.dimensions = [revenue, profit], [region]
    _attach_deployed_shape(original, db)
    rendered = replace(original, resolved_measures=[revenue, profit],
                       unshown_measure_names=frozenset({"profit"}))
    return original, rendered, db


@pytest.mark.asyncio
@pytest.mark.parametrize("copy_for_render", [False, True])
async def test_grouped_render_keeps_the_logged_optional_join(copy_for_render):
    """Bug-12040: publication reads the original request after rendering a copy."""
    from shared.model_change_impact import model_change_impact
    from src.logging.query_logger import _workload_dependency_trace

    original, rendered, db = _grouped_render_with_unshown_measure("HAVING SUM(profit) > 100")
    if not copy_for_render:
        original = rendered
    sql = await rewrite_for_source(rendered, db, target_dialect="postgres")
    trace = _workload_dependency_trace(original)
    unrelated, _, _ = _grouped_render_with_unshown_measure("HAVING SUM(profit) > 100")
    unrelated_trace = _workload_dependency_trace(unrelated)
    assert unrelated_trace["source_join_ids"] is None
    assert unrelated_trace["default_aggregation_measure_ids"] == []
    # A stored snapshot carries its ids as text.
    old = {"joins": [{"id": str(label_id("j-1")), "left_table_id": str(label_id("t-fact")),
                      "right_table_id": str(label_id("t-dim")), "left_column_id": str(label_id("c-fkey")),
                      "right_column_id": str(label_id("c-dkey")),
                      "population_participation": "enrichment_only"}]}
    changed = {"joins": [{**old["joins"][0], "right_column_id": "alternative_key"}]}
    assert model_change_impact(old, changed).trace_affected(trace)
    assert trace["source_join_ids"] == [str(label_id("j-1"))]
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("ATTACH DATABASE ':memory:' AS demo")
        connection.execute("CREATE TABLE demo.sales(amount NUMERIC, profit NUMERIC, country_id INTEGER)")
        connection.execute("CREATE TABLE demo.country(id INTEGER, country_name TEXT)")
        connection.executemany("INSERT INTO demo.sales VALUES (?, ?, ?)", [(100, 60, 1), (200, 60, 1), (50, 10, 2)])
        connection.executemany("INSERT INTO demo.country VALUES (?, ?)", [(1, "EU"), (2, "NA")])
        assert connection.execute(sql).fetchall() == [("EU", 300)]
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Period figure wrap: the asked period and the sort run on the outer query
# over the persona query, so they address the columns that query exposes.
# ---------------------------------------------------------------------------


def _period_wrap(monkeypatch, outer_name):
    from src.rewrite import source_sql

    def _lift(bound_query, _dims, *, predicate_stages=None):
        filters = list(bound_query.resolved_filters or [])
        return (
            [f for f in filters if f.dimension_name != outer_name],
            [f for f in filters if f.dimension_name == outer_name],
        )

    monkeypatch.setattr(source_sql, "_lift_period_figure_filters", _lift)


@pytest.mark.asyncio
async def test_period_wrap_filters_by_the_user_alias(monkeypatch):
    _period_wrap(monkeypatch, "region")
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region], grain=["region"],
        filters=[LogicalFilter("region", "eq", "EMEA")],
        raw_query="SELECT region AS r, SUM(amount) FROM modelx WHERE region = 'EMEA' GROUP BY region",
        select_expressions=[
            _se("region AS r", classification="passthrough", alias="r", inner_column="region"),
            _se("SUM(amount)", classification="analytical", agg_function="sum", inner_column="amount"),
        ],
    )
    db = _fact_db(dimensions=[region], measures=[amount])
    _attach_deployed_shape(bq, db)
    sql = await _build_source_sql(bq, db, target_dialect="postgres")

    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH ':memory:' AS demo")
    conn.execute("CREATE TABLE demo.sales (region TEXT, amount NUMERIC, qty INTEGER)")
    conn.executemany(
        "INSERT INTO demo.sales VALUES (?, ?, 1)",
        [("EMEA", 10), ("EMEA", 5), ("APAC", 7)],
    )
    rows = conn.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0]).fetchall()
    assert rows == [("EMEA", 15)]


class _FlatExpressionDB(FakeDB):
    """Bug-10981: flat bound expressions retain exact source grain and audits.

    Test escape: render-only fixtures did not exercise real bound passthrough
    dispatch through linked-fact finalization and both execution audits.
    Guard: persona bind, matching, source render/preserve, values and audit
    negatives below; metadata I/O only is substituted. Tier: T3.
    Native calendar/business acceptance is separate pending live evidence.
    """

    async def execute(self, statement):
        from shared.db.models import data_tag_columns
        if statement.selected_columns.contains_column(data_tag_columns.c.model_column_id):
            return _Result([])
        return await super().execute(statement)


@pytest.fixture
def constant_root_db(monkeypatch):
    """Reuse the real UUID-backed snapshot/hidden-leaf authoring scaffold."""
    from uuid import UUID
    from test_binder_hidden_select import _HiddenHierarchyDB, _real_source_dialect
    from shared.db.models import ModelColumn
    from shared.deploy_resolver_core import coerce_snapshot_column
    from src.rewrite import source_sql
    from src.semantic import snapshot_resolver as snapshots

    db = _HiddenHierarchyDB()
    region = dict(id=str(UUID(int=25)), model_table_id=db.snapshot["tables"][0]["id"],
                  column_name="region", data_type="text")
    db.snapshot["columns"].append(region)
    db.columns.append(orm_row(ModelColumn, region))
    db.snapshot["dimensions"].append(dict(id=str(UUID(int=26)), model_id=str(db.model.id),
        name="sparse_region", source_column_id=region["id"]))
    monkeypatch.setattr(source_sql, "_resolve_target_dialect", _real_source_dialect)
    snapshots.invalidate()
    snapshots.reset_request_pins()
    yield db
    snapshots.invalidate()
    snapshots.reset_request_pins()


async def _render_constant_root(db, sql, *, persona=None):
    from test_binder_hidden_select import _bind_hidden_hierarchy
    from src.semantic.snapshot_resolver import select_governed_fact_group_for_bound_query
    from src.routing.router import route_query

    bound = await _bind_hidden_hierarchy(db, sql, persona)
    await select_governed_fact_group_for_bound_query(bound, db, model_label="constant-root")
    # The real router finalizes only selected multi-fact groups. This fixture
    # (like the deployed sparse group) is one fact plus one ordinary dimension.
    decision = await route_query(bound, db, persona=persona,
        render_dialect="postgres")
    assert decision.route_type == "source"
    rendered = decision.rewritten_query
    return bound, rendered


def _constant_root_values(sql, *, sparse_rows=None):
    # Independent hand cohort, including a missing EU/P2 and duplicate captions.
    rows = sparse_rows if sparse_rows is not None else [
        ("EU", "P1", 100), ("EU", "P3", 300), ("EU", "P4", 400),
        ("US", "P1", 10), ("US", "P2", 20), ("US", "P3", 30), ("US", "P4", 40),
    ]
    with sqlite3.connect(":memory:") as connection:
        connection.execute("ATTACH ':memory:' AS fixture")
        connection.execute("CREATE TABLE fixture.sparse(region TEXT, product_key TEXT, amount NUMERIC)")
        connection.execute("CREATE TABLE fixture.products(product_key TEXT, caption TEXT)")
        connection.executemany("INSERT INTO fixture.sparse VALUES(?,?,?)", rows)
        connection.executemany("INSERT INTO fixture.products VALUES(?,?)",
                               [("P1", "Same"), ("P2", "Same"), ("P3", "Third"), ("P4", "Fourth")])
        cursor = connection.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0])
        return [column[0] for column in cursor.description], cursor.fetchall()


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("region", ["EU", "missing"])
@pytest.mark.parametrize("projection,grain,columns,expected", [
    ("product_root AS root, domain_product_key, sparse_region, SUM(sparse_amount) AS total",
     "product_root, domain_product_key, sparse_region", ["root", "domain_product_key", "sparse_region", "total"],
     [("All products", "P1", "EU", 100), ("All products", "P3", "EU", 300), ("All products", "P4", "EU", 400)]),
    ("product_root AS root, product_root AS repeated, SUM(sparse_amount) AS total",
     "product_root", ["root", "repeated", "total"], [("All products", "All products", 800)]),
    ("SUM(sparse_amount) AS total", "product_root", ["total"], [(800,)]),
])
async def test_constant_root_group_keeps_population_and_projection(
    constant_root_db, region, projection, grain, columns, expected,
):
    """Bug-10914: literal grouping must remain an expression, never disappear.

    Test escape: source UDA guards used nonconstant expressions; gateway tests
    isolated the query network. Guard: real snapshot/persona bind, single-fact
    source route/audit and populated/empty business values. Tier: T3.
    PostgreSQL/XMLA live acceptance remains separate from this offline guard.
    """
    from sqlglot import exp

    db = constant_root_db
    persona = db.persona("dimensions")
    persona.included_dimension_ids.append(db.snapshot["dimensions"][-1]["id"])
    order = " ORDER BY domain_product_key" if "domain_product_key" in grain else ""
    bound, rendered = await _render_constant_root(db,
        f"SELECT {projection} FROM hidden_hierarchy WHERE sparse_region='{region}' GROUP BY {grain}{order}",
        persona=persona)
    # SQLGlot accepts a bare string in GROUP BY but PostgreSQL's grammar does
    # not. Verify the owner keeps a real group expression at every output leg.
    groups = list(sqlglot.parse_one(rendered, read="postgres").find_all(exp.Group))
    assert groups
    assert all(not isinstance(key.unnest(), exp.Literal) for group in groups for key in group.expressions)
    actual_columns, actual_rows = _constant_root_values(rendered)
    assert actual_columns == columns
    assert actual_rows == (expected if region == "EU" else [])


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
async def test_constant_root_unicode_duplicates_nulls_and_denied_persona(constant_root_db):
    from fastapi import HTTPException
    from src.security.persona_gate import _PERSONA_DENY_ERROR_CODE

    db = constant_root_db
    db.snapshot["user_defined_attributes"][0]["expression"] = "'O''Brien Ω  '"
    bound, rendered = await _render_constant_root(db,
        "SELECT product_root AS root, SUM(sparse_amount) AS total FROM hidden_hierarchy GROUP BY product_root")
    columns, rows = _constant_root_values(rendered, sparse_rows=[
        ("EU", "P1", 100), ("EU", "P1", 100), ("EU", "P2", None), ("US", "P3", -30),
    ])
    assert columns == ["root", "total"]
    assert rows == [("O'Brien Ω  ", 170)]
    assert _constant_root_values(rendered, sparse_rows=[("EU", "P1", None)])[1] == [("O'Brien Ω  ", None)]
    assert _constant_root_values(rendered, sparse_rows=[])[1] == []
    with pytest.raises(HTTPException) as caught:
        await _render_constant_root(db,
            "SELECT product_root, SUM(sparse_amount) FROM hidden_hierarchy GROUP BY product_root",
            persona=db.persona("deny_root"))
    assert caught.value.status_code == 403
    assert caught.value.detail["error_code"] == _PERSONA_DENY_ERROR_CODE


def _flat_expression_fixture(*, population_participation="population_defining", aggregations_enabled=True):
    from uuid import UUID, uuid4
    from conftest import deployed_shape_from_rows
    from src.semantic.snapshot_resolver import DeployedShape

    ids = {name: str(uuid4()) for name in ("sales", "budget", "unrelated", "transaction_calendar", "signup_calendar")}
    tables = [_tbl(UUID(ids[name]), name, alias) for name, alias in
              (("unrelated", "u"), ("sales", "s"), ("budget", "b"))]
    columns = []
    column_ids = {}
    for table, names in (("sales", ("region", "amount", "secret", "transaction_date", "signup_date")),
                         ("budget", ("region", "value")), ("unrelated", ("other",))):
        for name in names:
            column_id = str(uuid4())
            column_ids[table, name] = column_id
            data_type = "numeric" if name in ("amount", "secret", "value") else "date" if name.endswith("date") else "text"
            columns.append(_col(UUID(column_id), UUID(ids[table]), name, data_type))
    calendar_joins = []
    for role in ("transaction", "signup"):
        alias = f"{role}_calendar"
        tables.append(_tbl(UUID(ids[alias]), "calendar", alias, "dimension"))
        for name in ("day_key", "fiscal_year", "fiscal_period"):
            column_id = str(uuid4())
            column_ids[alias, name] = column_id
            columns.append(_col(UUID(column_id), UUID(ids[alias]), name, "date" if name == "day_key" else "integer"))
        calendar_joins.append(types.SimpleNamespace(id=str(uuid4()), model_id=MODEL_ID,
            left_table_id=ids["sales"], right_table_id=ids[alias],
            left_column_id=column_ids["sales", f"{role}_date"], right_column_id=column_ids[alias, "day_key"],
            join_type="left", cardinality="many_to_one", population_participation="preserve_base_rows"))
    dimensions = [_dim(name, source_column_id=UUID(column_ids["sales", name]))
                  for name in ("region", "transaction_date", "signup_date")]
    measures = [_meas(name, source_column_id=UUID(column_ids[table, column]))
                for name, table, column in (("amount", "sales", "amount"), ("secret", "sales", "secret"), ("child", "budget", "value"))]
    udas, hierarchies = [], []
    for role in ("transaction", "signup"):
        for calendar in ("gregorian", "fiscal"):
            levels = []
            for ordinal, part in enumerate(("Year", "Month")):
                if calendar == "fiscal":
                    key_id = column_ids[f"{role}_calendar", "fiscal_year" if part == "Year" else "fiscal_period"]
                    key_source = "physical_column"
                    dimensions.append(_dim(f"{role}_{calendar}_{part}", source_column_id=UUID(key_id), is_time_dim=True))
                else:
                    key_id, key_source = str(uuid4()), "user_defined_attribute"
                    uda = _uda(UUID(key_id), f"{role}_{calendar}_{part}", UUID(ids["sales"]),
                               f"EXTRACT({part.upper()} FROM {role}_date)", output_data_type="integer")
                    udas.append(uda)
                    dimensions.append(_dim(uda.name, user_defined_attribute_id=UUID(key_id), is_time_dim=True))
                levels.append({"id": str(uuid4()), "name": part, "ordinal": ordinal,
                               "key_attribute_source": key_source, "key_attribute_id": key_id,
                               "time_unit": part.lower(), "attributes": []})
            hierarchies.append({"id": str(uuid4()), "name": f"{role}_{calendar}",
                                "type": "date_embedded" if calendar == "gregorian" else "explicit",
                                "dimension_kind": "time", "calendar_type": "standard" if calendar == "gregorian" else "fiscal",
                                "levels": levels})
    model = types.SimpleNamespace(id=uuid4(), slug="m", display_name="m", status="active",
                                  deployed_version_id=uuid4(), aggregations_enabled=aggregations_enabled)
    for field in [*dimensions, *measures]:
        field.id, field.model_id = uuid4(), model.id
    join = types.SimpleNamespace(id=str(uuid4()), model_id=model.id,
        left_table_id=ids["sales"], right_table_id=ids["budget"],
        left_column_id=column_ids["sales", "region"], right_column_id=column_ids["budget", "region"],
        join_type="left", cardinality="one_to_many", population_participation=population_participation)
    joins = [join, *calendar_joins]
    for row in [*tables, *udas, *joins]:
        row.model_id = model.id
    db = _FlatExpressionDB(tables=tables, columns=columns, joins=joins, udas=udas,
                           dimensions=dimensions, measures=measures)
    shape = DeployedShape(**vars(deployed_shape_from_rows(tables=tables, columns=columns,
        joins=joins, udas=udas, dimensions=dimensions, measures=measures)))
    shape.dimensions_by_id = {str(d.id): d for d in dimensions}
    shape.hierarchy_rows = hierarchies
    shape.fact_groups = [{"id": str(uuid4()), "table_bindings": [{"model_table_id": ids[name]} for name in names]}
                         for names in (("sales", "budget", "transaction_calendar", "signup_calendar"), ("unrelated",))]
    persona = types.SimpleNamespace(id=uuid4(), model_id=model.id, name="Fixture viewer",
        included_dimension_ids=[str(d.id) for d in dimensions],
        included_measure_ids=[str(m.id) for m in measures if m.name != "secret"],
        included_hierarchy_ids=[h["id"] for h in hierarchies], default_filters={})
    return model, shape, persona, db


async def _bind_flat_expression(sql, *, persona_enabled=True, **fixture_options):
    from unittest.mock import AsyncMock, patch
    from src.security.persona_gate import bind_query_with_persona_surface
    from src.semantic.snapshot_resolver import select_governed_fact_group_for_bound_query

    model, shape, persona, db = _flat_expression_fixture(**fixture_options)
    query = parse_sql_to_ir(sql, str(model.id))
    with (patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
          patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape))):
        bound = await bind_query_with_persona_surface(query, db,
            persona=persona if persona_enabled else None, defer_fact_group_selection=True)
    await select_governed_fact_group_for_bound_query(bound, db, model_label="fixture")
    return bound, db


def _flat_expression_values(sql, values, *, regions=None):
    with sqlite3.connect(":memory:") as connection:
        connection.executescript("CREATE TABLE sales(region TEXT, amount NUMERIC, secret NUMERIC, transaction_date DATE, signup_date DATE); CREATE TABLE budget(region TEXT,value NUMERIC)")
        connection.executescript("CREATE TABLE calendar(day_key DATE, fiscal_year INTEGER, fiscal_period INTEGER); INSERT INTO calendar VALUES('2024-03-31',2023,12),('2023-12-31',2023,9)")
        connection.executemany("INSERT INTO sales VALUES(?,?,999,'2024-03-31','2023-12-31')",
                               list(zip(regions or ["EMEA"] * len(values), values)))
        connection.executemany("INSERT INTO budget VALUES('EMEA',?)", [(1,), (2,), (30,), (20,)])
        cursor = connection.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0])
        return [column[0] for column in cursor.description], cursor.fetchall()


@pytest.mark.asyncio
@pytest.mark.parametrize("values,expected", [([-100, -50], (-150, 150)),
    ([-100, -50, 25], (-125, 175)), ([-50, -50, None], (-100, 100)),
    ([None, None], (None, None)), ([], (None, None))])
async def test_flat_inline_aggregate_keeps_siblings_and_exact_population(values, expected):
    from src.rewrite.fact_grain_sql import preserve_bound_measure_row_grain
    from src.routing.aggregate_matcher import find_best_aggregate, AggregateSkipReason

    bound, db = await _bind_flat_expression(
        "SELECT SUM(amount) AS signed_total, SUM(ABS(amount)) AS magnitude FROM m WHERE region='EMEA'")
    assert bound.has_passthrough_expressions
    identities = [(e.raw_text, e.classification, e.inner_column) for e in bound.logical_query.select_expressions]
    # The cache matcher sees the original row-expression identity before source admission.
    match = await find_best_aggregate(bound, db)
    assert AggregateSkipReason.PASSTHROUGH in match.skip_reasons
    flat = await rewrite_for_source(bound, db, target_dialect="postgres", allow_fanout=True)
    assert not bound.has_passthrough_expressions
    assert identities == [(e.raw_text, e.classification, e.inner_column) for e in bound.logical_query.select_expressions]
    decision = types.SimpleNamespace(rewritten_query=flat, target_dialect="postgres", security_compiled=None)
    rendered = await preserve_bound_measure_row_grain(bound, db, decision)
    columns, rows = _flat_expression_values(rendered, values)
    assert columns == ["signed_total", "magnitude"]
    assert rows == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("projection,columns,expected", [
    ("SUM(ABS(amount)) AS magnitude, SUM(amount) AS signed_total, SUM(amount) AS repeated", ["magnitude", "signed_total", "repeated"], (175, -125, -125)),
    ("SUM(amount) AS signed_total, SUM(ABS(amount)) AS magnitude, ABS(SUM(amount)) AS absolute_total", ["signed_total", "magnitude", "absolute_total"], (-125, 175, 125)),
    ("SUM(ABS(amount)) + SUM(amount) AS composed, SUM(amount) AS signed_total", ["composed", "signed_total"], (50, -125)),
])
async def test_flat_inline_aggregate_projection_occurrences(projection, columns, expected):
    from src.rewrite.fact_grain_sql import preserve_bound_measure_row_grain
    bound, db = await _bind_flat_expression(f"SELECT {projection} FROM m WHERE region='EMEA'")
    # Keep the projection assertion isolated from dispatch while using the
    # routed render owner, which records source tables and pre-injection SQL.
    flat = await rewrite_for_source(bound, db, target_dialect="postgres", allow_fanout=True)
    decision = types.SimpleNamespace(rewritten_query=flat, target_dialect="postgres", security_compiled=None)
    rendered = await preserve_bound_measure_row_grain(bound, db, decision)
    assert _flat_expression_values(rendered, [-100, -50, 25]) == (columns, [expected])




@pytest.mark.asyncio
async def test_flat_inline_expression_binds_only_persona_surface():
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as denied:
        await _bind_flat_expression("SELECT SUM(ABS(secret)) AS magnitude FROM m WHERE region='EMEA'")
    assert denied.value.status_code == 403
    assert denied.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"


@pytest.mark.asyncio
@pytest.mark.parametrize("role,calendar", [("transaction", "gregorian"), ("signup", "gregorian"),
                                           ("transaction", "fiscal"), ("signup", "fiscal")])
@pytest.mark.parametrize("aliased,order_reference", [(False, "semantic"), (True, "output"),
                                                     (True, "semantic"), (True, "ordinal")])
async def test_flat_calendar_bound_keys_keep_date_role_projection_and_order(role, calendar, aliased, order_reference):
    """Bug-10981: semantic sorts must survive aliased calendar projection.

    Test escape: alias-only sorts missed the captured original-name request.
    Guard: real persona bind/source/finalize, date owners, available sort
    identities and fiscal values; no mocked renderer or EXTRACT. Tier: T3.
    """
    from sqlglot import exp
    from src.rewrite.fact_grain_sql import preserve_bound_measure_row_grain
    hierarchy = f"{role}_{calendar}"
    names = [f"{hierarchy}.Year", f"{hierarchy}.Month"]
    outputs = ["year_key", "period_key"] if aliased else names
    projection = ", ".join(f'"{name}"' + (f' AS "{output}"' if aliased else "") for name, output in zip(names, outputs))
    keys = ", ".join(f'"{name}"' for name in names)
    ordering = "1, 2" if order_reference == "ordinal" else ", ".join(
        f'"{name}"' for name in (names if order_reference == "semantic" else outputs))
    bound, db = await _bind_flat_expression(f"SELECT {projection}, SUM(amount) AS total FROM m WHERE region='EMEA' GROUP BY {keys} ORDER BY {ordering}")
    flat = await rewrite_for_source(bound, db, target_dialect="postgres", allow_fanout=True)
    assert not bound.has_passthrough_expressions
    tree = sqlglot.parse_one(flat, read="postgres")
    assert not tree.find(exp.Subquery)
    assert [item.alias_or_name for item in tree.expressions] == outputs + ["total"]
    # The two independently bound calendars read their own declared physical date,
    # not a similarly named other-role date. No SQLite EXTRACT value claim.
    extracts = list(tree.expressions[0].find_all(exp.Extract)) + list(tree.expressions[1].find_all(exp.Extract))
    if calendar == "gregorian":
        assert extracts
        assert {column.name for extract in extracts for column in extract.find_all(exp.Column)} == {f"{role}_date"}
        assert {column.table for extract in extracts for column in extract.find_all(exp.Column)} == {"s"}
    else:
        assert not extracts
        assert [(item.this.table, item.this.name) for item in tree.expressions[:2]] == [
            (f"{role}_calendar", "fiscal_year"), (f"{role}_calendar", "fiscal_period")]
    rendered = await preserve_bound_measure_row_grain(bound, db,
        types.SimpleNamespace(rewritten_query=flat, target_dialect="postgres", security_compiled=None))
    final = sqlglot.parse_one(rendered, read="postgres")
    assert [item.alias_or_name for item in final.expressions] == outputs + ["total"]
    sort_keys = [item.this for item in final.args["order"].expressions]
    # The real parser resolves positional sorts to their selected dimensions.
    # Their final aliases, not literal spelling of the input, own the sort.
    assert [key.name for key in sort_keys] == outputs
    assert all(not key.table for key in sort_keys)
    if calendar == "fiscal":
        assert _flat_expression_values(rendered, [10, 20]) == (outputs + ["total"], [(2023, 12 if role == "transaction" else 9, 30)])


@pytest.mark.asyncio
@pytest.mark.parametrize("projection,ordering,predicate,columns,expected", [
    ('region AS "country name", region AS repeated, SUM(amount) AS total', 'region DESC',
     "signup_date = '2023-12-31'", ["country name", "repeated", "total"],
     [("US", "US", 3), ("PRIVATE", "PRIVATE", 999), ("EMEA", "EMEA", 30)]),
    ('region, SUM(amount) AS total', 'region DESC',
     "region <> 'PRIVATE'", ["region", "total"], [("US", 3), ("EMEA", 30)]),
    ('SUM(amount) AS total', 'region DESC', "region <> 'PRIVATE'", ["total"], [(3,), (30,)]),
    ('SUM(amount) AS total', 'region DESC', "signup_date = '2023-12-31'", ["total"], [(3,), (999,), (30,)]),
    ('region AS country, SUM(amount) AS total', '1 DESC',
     "region <> 'PRIVATE'", ["country", "total"], [("US", 3), ("EMEA", 30)]),
    ('region AS country, SUM(amount) AS total', 'country DESC',
     "region <> 'PRIVATE'", ["country", "total"], [("US", 3), ("EMEA", 30)]),
])
async def test_grouped_dimension_sort_keeps_projection_occurrences_and_population(projection, ordering, predicate, columns, expected):
    from src.rewrite.fact_grain_sql import preserve_bound_measure_row_grain

    bound, db = await _bind_flat_expression(
        f"SELECT {projection} FROM m WHERE {predicate} GROUP BY region ORDER BY {ordering}",
        population_participation="preserve_base_rows", aggregations_enabled=False)
    flat = await rewrite_for_source(bound, db, target_dialect="postgres")
    rendered = await preserve_bound_measure_row_grain(bound, db,
        types.SimpleNamespace(rewritten_query=flat, target_dialect="postgres", security_compiled=None))
    assert _flat_expression_values(rendered, [10, 20, 1, 2, 999],
        regions=["EMEA", "EMEA", "US", "US", "PRIVATE"]) == (columns, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [
    "SELECT SUM(ABS(amount)+child) AS x FROM m WHERE region='EMEA'",
    "SELECT SUM(ABS(amount)) AS x FROM m WHERE region='EMEA' OR region='US'",
    "SELECT SUM(ABS(amount)) OVER () AS x FROM m",
    "SELECT SUM(ABS(amount)) AS x FROM (SELECT amount FROM m) q",
    "WITH q AS (SELECT amount FROM m) SELECT SUM(ABS(amount)) AS x FROM q",
    "SELECT region AS r, SUM(ABS(amount)) AS x FROM m GROUP BY ROLLUP(region)",
])
async def test_flat_source_admission_does_not_relax_opaque_or_multi_owner_shapes(sql):
    from src.rewrite.fact_grain_sql import preserve_bound_measure_row_grain
    bound, db = await _bind_flat_expression(sql, persona_enabled=False)
    assert bound.has_passthrough_expressions
    flat = await rewrite_for_source(bound, db, target_dialect="postgres", allow_fanout=True)
    assert bound.has_passthrough_expressions
    with pytest.raises(SemanticBindingError):
        await preserve_bound_measure_row_grain(bound, db,
            types.SimpleNamespace(rewritten_query=flat, target_dialect="postgres", security_compiled=None))


@pytest.mark.asyncio
async def test_flat_inline_aggregate_preserves_compiled_rls_owner_population():
    from shared.security.predicate_compiler import compile_row_security
    from src.security import Principal
    from src.routing.router import _inject_security_where
    from src.rewrite.fact_grain_sql import preserve_bound_measure_row_grain
    from test_row_security_routing import _role_rule

    bound, db = await _bind_flat_expression("SELECT SUM(amount) AS signed_total, SUM(ABS(amount)) AS magnitude FROM m")
    rule = _role_rule("s.region", "dimension_equals('s.region', 'EMEA')", ["viewer"])
    sales_id = next(tid for tid, row in bound.deployed_shape.tables_by_id.items()
                    if row.get("physical_name") == "sales")

    class _PolicyDB:
        async def execute(self, statement):
            if statement.column_descriptions[0]["entity"].__name__ == "RowSecurityRule":
                return _Result([rule])
            return _Result([("region", "sales", "region", sales_id, "text")])

    compiled = await compile_row_security(bound.model.id,
        Principal(user_identity="fixture@unit.invalid", roles=frozenset({"viewer"})), _PolicyDB())
    # Bug-12553: each owner keeps its table identity, not only the column and relation.
    assert compiled.security_column_owners == (("region", "sales", sales_id),)
    flat = await rewrite_for_source(bound, db, target_dialect="postgres", allow_fanout=True,
                                    security_column_owners=compiled.security_column_owners)
    secured = _inject_security_where(flat, compiled, dialect="postgres")
    rendered = await preserve_bound_measure_row_grain(bound, db,
        types.SimpleNamespace(rewritten_query=secured, target_dialect="postgres", security_compiled=compiled))
    assert _flat_expression_values(rendered, [-100, -50, 999], regions=["EMEA", "EMEA", "PRIVATE"]) == (["signed_total", "magnitude"], [(-150, 150)])


@pytest.mark.asyncio
async def test_flat_inline_aggregate_cls_restriction_is_applied_before_binding():
    from unittest.mock import AsyncMock, patch
    from fastapi import HTTPException
    from src.security.persona_gate import bind_query_with_persona_surface
    from test_binder_visibility_cascade import _ClsColumnsDB
    model, shape, persona, _ = _flat_expression_fixture()
    restricted = next(measure.source_column_id for measure in shape.measures if measure.name == "amount")
    with (patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)),
          patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape))):
        with pytest.raises(HTTPException) as denied:
            await bind_query_with_persona_surface(
                parse_sql_to_ir("SELECT SUM(ABS(amount)) AS x FROM m", str(model.id)),
                _ClsColumnsDB([restricted]), persona=persona, defer_fact_group_selection=True)
    assert denied.value.status_code == 403
    assert denied.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["negative", "transaction_gregorian", "signup_gregorian", "transaction_fiscal", "signup_fiscal"])
async def test_disabled_aggregation_flat_expressions_use_preserve_base_source_route(case):
    from src.routing.router import route_query
    if case == "negative":
        projection, tail = "SUM(amount) AS signed_total, SUM(ABS(amount)) AS magnitude", ""
        outputs = ["signed_total", "magnitude"]
    else:
        projection = f'"{case}.Year" AS year_key, "{case}.Month" AS period_key, SUM(amount) AS total'
        tail = f' GROUP BY "{case}.Year", "{case}.Month" ORDER BY "{case}.Year", "{case}.Month"'
        outputs = ["year_key", "period_key", "total"]
    bound, db = await _bind_flat_expression(
        f"SELECT {projection} FROM m WHERE region='EMEA'{tail}",
        population_participation="preserve_base_rows", aggregations_enabled=False)
    # The actual disabled-aggregation router branch supplies the default
    # allow_fanout=False; do not emulate the force-source branch's True.
    decision = await route_query(bound, db, render_dialect="postgres")
    assert decision.route_type == "source"
    assert not bound.has_passthrough_expressions
    tree = sqlglot.parse_one(decision.rewritten_query, read="postgres")
    assert [item.alias_or_name for item in tree.expressions] == outputs
    if case != "negative":
        assert [item.this.name for item in tree.args["order"].expressions] == outputs[:2]
    if case == "negative":
        assert _flat_expression_values(decision.rewritten_query, [-100, -50]) == (outputs, [(-150, 150)])
    elif case.endswith("fiscal"):
        assert _flat_expression_values(decision.rewritten_query, [10, 20]) == (outputs, [(2023, 12 if case.startswith("transaction") else 9, 30)])


@pytest.mark.asyncio
async def test_period_wrap_sorts_by_an_aggregate_expression(monkeypatch):
    """Bug-10849: the aggregate sort key is computed in the inner query and
    the outer query sorts by it, after the asked filter and before the limit."""
    _period_wrap(monkeypatch, "region")
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region], grain=["region"],
        filters=[LogicalFilter("region", "in", ["EMEA", "APAC"])],
        order_by=[], has_unresolvable_order=True, limit=1,
        raw_query=(
            "SELECT region, SUM(amount) FROM modelx WHERE region IN ('EMEA', 'APAC') "
            "GROUP BY region ORDER BY SUM(amount) DESC LIMIT 1"
        ),
        select_expressions=[
            _se("region", classification="passthrough", inner_column="region"),
            _se("SUM(amount)", classification="analytical", agg_function="sum", inner_column="amount"),
        ],
    )
    db = _fact_db(dimensions=[region], measures=[amount])
    _attach_deployed_shape(bq, db)
    sql = await _build_source_sql(bq, db, target_dialect="postgres")

    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH ':memory:' AS demo")
    conn.execute("CREATE TABLE demo.sales (region TEXT, amount NUMERIC, qty INTEGER)")
    conn.executemany(
        "INSERT INTO demo.sales VALUES (?, ?, 1)",
        [("EMEA", 10), ("EMEA", 5), ("APAC", 70), ("LATAM", 900)],
    )
    rows = conn.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0]).fetchall()
    assert rows == [("APAC", 70)]


@pytest.mark.asyncio
async def test_period_wrap_sorts_an_aliased_measure_by_its_alias(monkeypatch):
    """Bug-10737: the inner query exposes the measure only as ``total``; a
    sort by the model name must use that alias."""
    _period_wrap(monkeypatch, "region")
    region = _dim("region", source_column_id=label_id("c-region"))
    amount = _meas("amount", source_column_id=label_id("c-amount"))
    bq = _bound(
        measures=[amount], dimensions=[region], grain=["region"],
        filters=[LogicalFilter("region", "in", ["EMEA", "APAC"])],
        order_by=[("amount", "DESC")], limit=1,
        raw_query=(
            "SELECT region, SUM(amount) AS total FROM modelx WHERE region IN ('EMEA', 'APAC') "
            "GROUP BY region ORDER BY amount DESC LIMIT 1"
        ),
        select_expressions=[
            _se("region", classification="passthrough", inner_column="region"),
            _se("SUM(amount) AS total", classification="analytical", agg_function="sum",
                inner_column="amount", alias="total"),
        ],
    )
    db = _fact_db(dimensions=[region], measures=[amount])
    _attach_deployed_shape(bq, db)
    sql = await _build_source_sql(bq, db, target_dialect="postgres")
    assert 'ORDER BY "total" DESC' in sql

    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH ':memory:' AS demo")
    conn.execute("CREATE TABLE demo.sales (region TEXT, amount NUMERIC, qty INTEGER)")
    conn.executemany(
        "INSERT INTO demo.sales VALUES (?, ?, 1)",
        [("EMEA", 10), ("EMEA", 5), ("APAC", 7), ("AMER", 99)],
    )
    rows = conn.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0]).fetchall()
    assert rows == [("EMEA", 15)]
