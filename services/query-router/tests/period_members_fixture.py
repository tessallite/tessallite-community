"""A model with three date hierarchies for the period-member known answers.

The fact ``sales`` has one date. Three hierarchies are built on it:

* ``h-cal``: year / quarter / month / day written as formulas of the date
  (the shape the product generates from a date column; the day key is the
  full date);
* ``h-fiscal``: a fiscal calendar table (year starts in April) with its own
  year, quarter, period and day-of-month columns;
* ``h-retail``: a retail calendar table (weeks grouped 4-4-5 into periods)
  with its own year, period and week columns.

The data starts mid-year and mid-month (2020-10-05), has no row at all in
April 2021, holds 29 February 2024 and the 53rd ISO week of 2020, and one
region is missing in several periods. Amounts are distinct powers of two, so
a total names exactly the rows it holds.

Only for tests: the calendar rows are written here the way a modeller's
calendar table would hold them. The product never computes them.
"""
from __future__ import annotations

import types
from contextlib import ExitStack
from datetime import date as Date, timedelta
from unittest.mock import AsyncMock, patch
from uuid import NAMESPACE_URL, UUID, uuid5

from conftest import attach_fixture_deployed_shape
from result_fakes import ScalarResult

from shared.db.models import (
    DataSource,
    HierarchyDefinition,
    HierarchyLevel,
    Join,
    Measure,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
    data_tag_columns,
)
from src.parsing.sql_parser import parse_sql_to_ir
from src.rewrite.query_rewriter import _build_source_sql
from src.rewrite.source_sql import rewrite_for_source
from src.semantic.binder import bind_query_to_model
from label_ids import label_id

_DATES = [
    "2020-10-05", "2020-10-20", "2020-11-11", "2020-12-28", "2020-12-31",
    "2021-01-02", "2021-01-05", "2021-02-28", "2021-03-15", "2021-05-10",
    "2021-07-07", "2021-08-08", "2021-09-09",
    "2021-10-05", "2021-10-21", "2021-11-11", "2021-12-28",
    "2022-01-05", "2022-02-28", "2022-03-01", "2022-10-05",
    "2023-02-28", "2023-03-01", "2024-02-28", "2024-02-29", "2024-03-01",
]
# Region US has no row on every third date: a slice with missing periods.
ROWS = []
for _i, _d in enumerate(_DATES):
    ROWS.append((_d, "EU", 2 ** (2 * _i), 100 + _i % 4))
    if _i % 3:
        ROWS.append((_d, "US", 2 ** (2 * _i + 1), 200 + _i % 3))


def fiscal_row(day: Date) -> tuple:
    fyear = day.year if day.month >= 4 else day.year - 1
    period = (day.month - 4) % 12 + 1
    return (day.isoformat(), fyear, (period - 1) // 3 + 1, period, day.day)


def retail_row(day: Date) -> tuple:
    year, week, _ = (day + timedelta(days=1)).isocalendar()
    quarter, in_quarter = divmod(min(week, 52) - 1, 13)
    period = quarter * 3 + (1 if in_quarter < 4 else 2 if in_quarter < 8 else 3)
    return (day.isoformat(), year, period, week)


SCHEMA_SQL = """
CREATE TABLE {s}.sales (d date, region text, amount numeric, cust integer);
CREATE TABLE {s}.fcal (date_key date, fyear integer, fquarter integer, fperiod integer, fday integer);
CREATE TABLE {s}.rcal (date_key date, ryear integer, rperiod integer, rweek integer);
"""

# column id -> (table id, column name, type)
_COLUMNS = {
    label_id("c-d"): (label_id("t-fact"), "d", "date"),
    label_id("c-region"): (label_id("t-fact"), "region", "text"),
    label_id("c-amount"): (label_id("t-fact"), "amount", "numeric"),
    label_id("c-cust"): (label_id("t-fact"), "cust", "integer"),
    label_id("c-fkey"): (label_id("t-fcal"), "date_key", "date"),
    label_id("c-fyear"): (label_id("t-fcal"), "fyear", "integer"),
    label_id("c-fquarter"): (label_id("t-fcal"), "fquarter", "integer"),
    label_id("c-fperiod"): (label_id("t-fcal"), "fperiod", "integer"),
    label_id("c-fday"): (label_id("t-fcal"), "fday", "integer"),
    label_id("c-rkey"): (label_id("t-rcal"), "date_key", "date"),
    label_id("c-ryear"): (label_id("t-rcal"), "ryear", "integer"),
    label_id("c-rperiod"): (label_id("t-rcal"), "rperiod", "integer"),
    label_id("c-rweek"): (label_id("t-rcal"), "rweek", "integer"),
}
_UDAS = {
    label_id("u-y"): ("y", "EXTRACT(YEAR FROM d)", "integer"),
    label_id("u-q"): ("q", "EXTRACT(QUARTER FROM d)", "integer"),
    label_id("u-m"): ("m", "EXTRACT(MONTH FROM d)", "integer"),
    label_id("u-day"): ("day", "CAST(d AS DATE)", "date"),
    label_id("u-ym"): ("ym", "EXTRACT(YEAR FROM d) * 100 + EXTRACT(MONTH FROM d)", "integer"),
}



def _dim(id_, name, column_id=None, time=False, uda_id=None):
    return types.SimpleNamespace(
        id=id_, model_id=label_id("m1"), name=name, display_name=name,
        source_column_id=column_id, user_defined_attribute_id=uda_id,
        is_time_dim=time, time_grain=None,
    )


DIMENSIONS = [
    _dim(label_id("d-d"), "d", label_id("c-d"), True),
    _dim(label_id("d-region"), "region", label_id("c-region")),
    _dim(label_id("d-y"), "y", None, True, label_id("u-y")),
    _dim(label_id("d-q"), "q", None, True, label_id("u-q")),
    _dim(label_id("d-m"), "m", None, True, label_id("u-m")),
    _dim(label_id("d-day"), "day", None, True, label_id("u-day")),
    _dim(label_id("d-ym"), "ym", None, True, label_id("u-ym")),
    _dim(label_id("d-fyear"), "fyear", label_id("c-fyear"), True),
    _dim(label_id("d-fquarter"), "fquarter", label_id("c-fquarter"), True),
    _dim(label_id("d-fperiod"), "fperiod", label_id("c-fperiod"), True),
    _dim(label_id("d-fday"), "fday", label_id("c-fday"), True),
    _dim(label_id("d-ryear"), "ryear", label_id("c-ryear"), True),
    _dim(label_id("d-rperiod"), "rperiod", label_id("c-rperiod"), True),
    _dim(label_id("d-rweek"), "rweek", label_id("c-rweek"), True),
]

# kind -> n. Every kind the product accepts.
KINDS = {
    "lag": None, "lead": None, "pct_change": None,
    "prior_year": None, "prior_quarter": None, "prior_month": None, "prior_week": None,
    "same_period_last_year": None, "yoy_growth": None, "yoy_growth_pct": None, "cagr": 2,
    "ytd": None, "qtd": None, "mtd": None, "wtd": None, "period_to_date": None,
    "ytd_prior_year": None,
    "trailing_n": 3, "last_n_periods": 2, "moving_avg_n": 3,
}


def _measure(name, *, agg="sum", column=label_id("c-amount"), kind=None, base=None, n=None,
             hierarchy=None):
    return types.SimpleNamespace(
        id=label_id(f"m-{name}"), model_id=label_id("m1"), name=name, display_name=name,
        measure_type="standard", default_agg=agg, is_additive=kind is None,
        source_column_id=label_id(column), user_defined_attribute_id=None,
        expression=None, calc_agg_mode=None, variant_kind=kind,
        variant_of_measure_id=label_id(f"m-{base}") if base else None, variant_n=n,
        is_invalid=False, invalid_reason=None, semi_additive_behavior=None,
        semi_additive_account_column_id=None,
        hierarchy_id=label_id(hierarchy) if hierarchy is not None else None,
        resolved_date_col_id=None,
        date_dimension_column_id=label_id("c-d"), date_dimension_uda_id=None,
        resolved_calendar_id=None, calendar_model_table_id=None,
    )


MEASURES = (
    [_measure("sales"), _measure("avg_sales", agg="avg"),
     _measure("customers", agg="count_distinct", column=label_id("c-cust"))]
    + [_measure(f"sales_{kind}", kind=kind, base="sales", n=n) for kind, n in KINDS.items()]
    + [_measure(f"avg_sales_{kind}", agg="avg", kind=kind, base="avg_sales", n=KINDS[kind])
       for kind in ("ytd", "prior_year", "ytd_prior_year", "lag", "moving_avg_n")]
    # Saved before the rule: a trailing sum on an average (Bug-11019).
    + [_measure("avg_sales_trailing_n", agg="avg", kind="trailing_n", base="avg_sales", n=3)]
    + [_measure("customers_ytd", agg="count_distinct", column=label_id("c-cust"),
                kind="ytd", base="customers"),
       _measure("customers_prior_year", agg="count_distinct", column=label_id("c-cust"),
                kind="prior_year", base="customers")]
    # Declared on the fiscal calendar: with only the date on a report (a
    # Timeline range) they follow that hierarchy, whose day is a day of the
    # month.
    + [_measure(f"fiscal_sales_{kind}", kind=kind, base="sales", hierarchy=label_id("h-fiscal"))
       for kind in ("prior_year", "ytd", "ytd_prior_year", "lag")]
    # Running distinct counts whose year is a column of a calendar table:
    # with only the date on a report, that table is not otherwise read.
    + [_measure(f"{name}_customers_ytd", agg="count_distinct", column=label_id("c-cust"),
                kind="ytd", base="customers", hierarchy=hierarchy)
       for name, hierarchy in (("fiscal", label_id("h-fiscal")), ("retail", label_id("h-retail")))]
)


def _calculated(name, expression, mode):
    measure = _measure(name)
    measure.measure_type, measure.source_column_id = "calculated", None
    measure.expression, measure.calc_agg_mode = expression, mode
    measure.is_additive = False
    return measure


# Calculated once per group from finished figures, and once per row; each with
# its prior year and year to date.
MEASURES += [
    _calculated("net_sales", 'measure("sales") - measure("customers")', "expression_as_written"),
    _calculated("double_sales", 'measure("sales") * 2', "per_row_then_aggregate"),
]
for _base in ("net_sales", "double_sales"):
    for _kind in ("prior_year", "ytd"):
        _comparison = _measure(f"{_base}_{_kind}", kind=_kind, base=_base)
        _comparison.source_column_id = None
        MEASURES.append(_comparison)


# A closing balance: alone in a grouped SELECT it is the last date's total.
_closing = _measure("closing")
_closing.semi_additive_behavior = "last_non_empty"
MEASURES.append(_closing)


def _hierarchy(id_, date_source, levels, default=False):
    return {
        "id": label_id(id_), "name": id_, "dimension_kind": "time", "is_default_time": default,
        "calendar_type": {"h-retail": "retail_445", "h-fiscal": "fiscal"}.get(id_, "standard"),
        "fiscal_year_start_month": 4 if id_ == "h-fiscal" else None,
        "date_config": {"source_attribute_id": label_id(date_source),
                        "source_attribute_source": "physical_column"},
        "levels": [
            {"id": label_id(f"{id_}-{ordinal}"), "ordinal": ordinal, "name": unit,
             "key_attribute_id": label_id(key), "time_unit": unit,
             "key_attribute_source": ("user_defined_attribute" if key.startswith("u-")
                                      else "physical_column")}
            for ordinal, (key, unit) in enumerate(levels)
        ],
    }


HIERARCHIES = [
    _hierarchy("h-cal", "c-d", [("u-y", "year"), ("u-q", "quarter"), ("u-m", "month"), ("u-day", "day")], True),
    _hierarchy("h-month-key", "c-d", [("u-ym", "month")]),
    _hierarchy("h-fiscal", "c-fkey", [("c-fyear", "year"), ("c-fquarter", "quarter"),
                                      ("c-fperiod", "month"), ("c-fday", "day")]),
    _hierarchy("h-retail", "c-rkey", [("c-ryear", "year"), ("c-rperiod", "month"), ("c-rweek", "week")]),
]

_JOINS = [
    types.SimpleNamespace(
        id=label_id(f"j-{table}"), model_id=label_id("m1"), left_table_id=label_id("t-fact"), right_table_id=table,
        left_column_id=label_id("c-d"), right_column_id=key, join_type="left",
        cardinality="many_to_one", population_participation=None,
    )
    for table, key in ((label_id("t-fcal"), label_id("c-fkey")), (label_id("t-rcal"), label_id("c-rkey")))
]


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return ScalarResult(self._rows)

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None

    def first(self):
        return self._rows[0] if self._rows else None


class FakeModelDB:
    """Serves the model's physical graph for one PostgreSQL schema.

    ``restricted_columns``: the model columns the persona's column security
    withholds.
    """

    def __init__(self, schema: str, restricted_columns=None):
        self._schema = schema
        self._restricted = (
            [label_id(column) for column in restricted_columns]
            if restricted_columns is not None else None
        )

    async def execute(self, stmt):
        descriptions = getattr(stmt, "column_descriptions", None) or [{}]
        entity = descriptions[0].get("entity")
        if entity is ModelTable:
            return _Result([
                types.SimpleNamespace(
                    id=tid, model_id=label_id("m1"), physical_name=f"{self._schema}.{name}",
                    alias=name, table_type=kind, source_id=label_id("s1"),
                )
                for tid, name, kind in ((label_id("t-fact"), "sales", "fact"),
                                        (label_id("t-fcal"), "fcal", "dim_detail"),
                                        (label_id("t-rcal"), "rcal", "dim_detail"))
            ])
        if entity is ModelColumn:
            return _Result([
                types.SimpleNamespace(id=label_id(cid), model_table_id=label_id(tid), column_name=name, data_type=dtype)
                for cid, (tid, name, dtype) in _COLUMNS.items()
            ])
        if entity is Measure:
            return _Result(MEASURES)
        if entity is Join:
            return _Result(_JOINS)
        if entity is UserDefinedAttribute:
            return _Result([
                types.SimpleNamespace(
                    id=uid, model_id=label_id("m1"), table_id=label_id("t-fact"), name=name,
                    expression=expression, output_data_type=dtype,
                    validated=True, validation_error=None,
                )
                for uid, (name, expression, dtype) in _UDAS.items()
            ])
        if entity in (DataSource, HierarchyDefinition, HierarchyLevel):
            return _Result([])
        if descriptions[0].get("expr") is data_tag_columns.c.model_column_id:
            return _Result(self._restricted or [])
        return _Result([])

    async def get(self, model_cls, pk):
        return None


def _shape():
    from src.semantic.snapshot_resolver import DeployedShape

    names = {name for _tid, name, _dtype in _COLUMNS.values()}
    return DeployedShape(
        measures=MEASURES, dimensions=DIMENSIONS, hidden_column_ids=set(),
        physical_columns_all=names, physical_columns_visible=names,
        hierarchy_rows=HIERARCHIES,
        columns_by_id={
            str(cid): {"id": str(cid), "column_name": name, "data_type": dtype}
            for cid, (_tid, name, dtype) in _COLUMNS.items()
        },
        user_defined_attribute_rows=[
            {"id": uid, "table_id": label_id("t-fact"), "name": name}
            for uid, (name, _expression, _dtype) in _UDAS.items()
        ],
        uda_column_ref_rows=_uda_column_refs(),
    )


def _uda_column_refs() -> list[dict]:
    """The fact columns each attribute's expression reads, as the model
    service records them (``uda_column_refs``)."""
    import sqlglot
    from sqlglot import exp

    by_name = {name: cid for cid, (tid, name, _dtype) in _COLUMNS.items() if tid == label_id("t-fact")}
    refs = []
    for uid, (_name, expression, _dtype) in _UDAS.items():
        read = {
            node.name for node in sqlglot.parse_one(expression, read="postgres").find_all(exp.Column)
        }
        refs.extend(
            {"attribute_id": str(label_id(uid)), "column_id": str(label_id(by_name[name]))}
            for name in sorted(read) if name in by_name
        )
    return refs


def persona(dimension_names, *, without_measures=()) -> types.SimpleNamespace:
    """A persona whose model holds the named dimensions and every measure
    except ``without_measures``."""
    import uuid

    return types.SimpleNamespace(
        id=uuid.uuid4(), model_id=label_id("m1"), name="Analyst",
        included_measure_ids=[m.id for m in MEASURES if m.name not in without_measures],
        included_dimension_ids=[d.id for d in DIMENSIONS if d.name in dimension_names],
        included_hierarchy_ids=[], default_filters={},
    )


async def compile_source_sql(raw_sql: str, schema: str, *, persona=None, with_bound=False,
                             measure_filters=(), restricted_columns=None, period_composition=None):
    """parse -> persona gate -> bind -> source SQL: the product's own path,
    PostgreSQL form. With ``persona`` the query binds through the real persona
    gate (``bind_query_with_persona_surface``), which publishes the caller's
    surface. ``measure_filters`` are structured grouped-value conditions
    ``(measure name, operator, value)``, as the JSON query API sends them.
    ``restricted_columns`` are the columns the persona's column security
    withholds. ``period_composition`` records the statement's parts and reads
    them from relations (``rewrite.period_composition``)."""
    shape = _shape()
    lq = parse_sql_to_ir(raw_sql, label_id("m1"), protocol="jdbc")
    if measure_filters:
        from dataclasses import replace

        from src.ir.logical_query import LogicalMeasurePredicate

        lq = replace(lq, measure_filters=[
            LogicalMeasurePredicate(
                measure_id=label_id(f"m-{name}"), operator=operator, value=value,
                effective_aggregation="sum",
            )
            for name, operator, value in measure_filters
        ])
    db = FakeModelDB(schema, restricted_columns)
    model = types.SimpleNamespace(
        id=label_id("m1"), slug="shop", display_name="shop", deployed_version_id="v1", project=None,
    )
    with ExitStack() as stack:
        stack.enter_context(patch(
            "src.semantic.binder._load_model", new=AsyncMock(return_value=model),
        ))
        stack.enter_context(patch(
            "src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape),
        ))
        if persona is None:
            bound = await bind_query_to_model(lq, AsyncMock(), include_hidden=False)
        else:
            from src.security.persona_gate import (
                bind_query_with_persona_surface, merge_default_filters,
            )

            bound = await bind_query_with_persona_surface(lq, db, persona=persona)
            merge_default_filters(persona, bound)
    persona_surface = bound.persona_date_surface
    await attach_fixture_deployed_shape(bound, db)
    bound.deployed_shape.dimensions = DIMENSIONS
    bound.deployed_shape.measures = MEASURES
    bound.deployed_shape.hierarchy_rows = HIERARCHIES
    bound.persona_date_surface = persona_surface
    if period_composition is None:
        # The caller's own SQL over finished model values: the inner model
        # query binds again over the same surface.
        if bound.binding_surface is not None:
            bound.binding_surface.deployed_shape = bound.deployed_shape
        sql = await rewrite_for_source(bound, db, target_dialect="postgres")
    else:
        sql = await _build_source_sql(
            bound, db, target_dialect="postgres", period_composition=period_composition,
        )
    # ``with_bound``: also the bound query and the model reader, for callers
    # that run the pre-execution audits on the statement.
    return (sql, bound, db) if with_bound else sql
