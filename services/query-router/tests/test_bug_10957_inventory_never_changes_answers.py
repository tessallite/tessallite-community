"""Bug-10957: aggregates and pockets change speed, never the answer.

Owner rule: "aggregates are dynamic performance boosters and not metadata
objects". Field compatibility used to refuse a non-additive, semi-additive,
variant, calculated or count-distinct measure with any dimension outside the
grain of an aggregate that carried it. That rule is removed, so the router is
now the only thing between such a query and a stored statistic.

This file proves, per measure kind, that a query whose grain no aggregate
covers exactly is computed from the source and never re-aggregated from a
coarser or finer aggregate, and that a pocket never changes the number either.
Every case goes through the real parser, binder, router and rewriters. The
routed SQL is EXECUTED (SQLite runs the canonical SQL unchanged) on a source
table and on aggregate and pocket tables BUILT FROM THAT SOURCE TABLE in the
same database, and compared with the routed SQL of the same query when the
model has no aggregate and no pocket at all.

The stored statistics are built at the aggregate's own grain, so a route that
rolled them up to another grain would return a different number on the fixture
rows below (average of averages, sum of distinct counts, sum of balances).

Test escape: the matcher's exact-grain gate was pinned per kind by matcher
unit tests that asserted the skip reason, never an executed number; the
measure backed by a user-defined attribute, the derived-expression aggregate
route and an explicit aggregate around a calculated or variant measure on the
pocket route had no test. Guard: this file. Tier: T3 (wrong numbers).

Bug-10991 (found here): an expression-keyed aggregate answered an aggregate
around a semi-additive measure or a time variant that the source refuses, and
the pocket rewrite sent an aggregate around a calculated measure or a time
variant to the pocket. Both rewrites now decline; the last two sections pin it.

Bug-10992: a pocket table holds each source column once, under the source
column's name or under the name of one model field that reads it. The pocket
rewrite keeps the caller's statement, so a statement that named any other
field of the same column failed at the pocket's database. The rewrite now
serves only a statement whose every column the pocket's own record lists.
"""
from __future__ import annotations

import sqlite3
import types
from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

import sqlglot
from sqlglot import exp

from sqlalchemy.sql.elements import TextClause

from conftest import (
    attach_fixture_deployed_shape, make_agg_col, make_aggregate, pocket_columns,
)
from result_fakes import ScalarResult
from test_derived_exact_serving import derived_serving_system_session  # noqa: F401

from shared.db.models import (
    DataSource,
    Join,
    Measure,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
)
from src.ir.logical_query import PocketMatchResult
from src.parsing.sql_parser import parse_sql_to_ir
from src.routing.router import route_query
from src.semantic.binder import bind_query_to_model
from label_ids import label_id

pytestmark = pytest.mark.unit

# A small declared namespace for direct-match and quoting proofs.
_NAMES_ONLY = types.SimpleNamespace(
    resolved_dimensions=[types.SimpleNamespace(name="region", source_column_id="region")],
    resolved_measures=[],
    deployed_shape=types.SimpleNamespace(
        columns_by_id={name: {"column_name": name} for name in ("region", "total")},
        dimensions=[], measures=[],
    ),
)


@pytest.mark.parametrize("invalid", ["absent", "old_run", "old_version", "malformed"])
def test_the_pocket_column_proof_requires_the_current_build(invalid):
    from src.rewrite.pocket import _column_proof_failure

    pocket = types.SimpleNamespace(**pocket_columns("amount"))
    if invalid == "absent":
        pocket.row_manifest = None
    elif invalid == "old_run":
        pocket.row_manifest["build_refresh_run_id"] = "previous-run"
    elif invalid == "old_version":
        pocket.row_manifest["manifest_version"] = -1
    else:
        pocket.row_manifest["columns"] = ["amount"]
    failure = _column_proof_failure(
        sqlglot.parse_one("SELECT SUM(amount) FROM shop", read="postgres"), pocket, _NAMES_ONLY,
    )
    assert failure is not None

_COLUMNS = {
    label_id("c-date"): ("sale_date", "date"),
    # A second date of the same fact: each row ships in the other month.
    label_id("c-ship"): ("ship_date", "date"),
    label_id("c-month"): ("sale_month", "text"),
    # The years the two dates fall in, as the model's own columns.
    label_id("c-year"): ("sale_year", "text"),
    label_id("c-ship-year"): ("ship_year", "text"),
    label_id("c-region"): ("region", "text"),
    label_id("c-city"): ("city", "text"),
    label_id("c-customer"): ("customer", "text"),
    label_id("c-amount"): ("amount", "numeric"),
    label_id("c-bal"): ("bal", "numeric"),
}
_UDA_ID = label_id("u-net")
_UDA_SQL = "amount - 1"

# (sale_date, region, city, customer, amount, bal). Group sizes differ inside
# each region and customers repeat across cities, so an average of the city
# averages, a sum of the city distinct counts and a sum of balances all differ
# from the true region value.
ROWS = [
    ("2025-01-31", "EU", "Paris", "c1", 10, 100),
    ("2025-01-31", "EU", "Paris", "c2", 20, 50),
    ("2025-02-28", "EU", "Paris", "c1", 30, 120),
    ("2025-02-28", "EU", "Rome", "c1", 100, 70),
    ("2025-01-31", "US", "Austin", "c3", 7, 10),
    ("2025-02-28", "US", "Austin", "c3", 9, 30),
    ("2025-02-28", "US", "Boston", "c3", 50, 5),
    ("2025-02-28", "US", "Boston", "c4", 2, 8),
]


def _dim(name, column_id, time_grain=None):
    return types.SimpleNamespace(
        id=label_id(f"d-{name}"), model_id=label_id("m1"), name=name, display_name=name,
        source_column_id=column_id, user_defined_attribute_id=None,
        is_time_dim=time_grain is not None, time_grain=time_grain,
    )


def _ship_date(sale_date: str) -> str:
    return "2025-02-28" if sale_date == "2025-01-31" else "2025-01-31"


def _measure(name, agg, column_id, *, additive=None, uda_id=None, behavior=None,
             expression=None, variant=None, base="total", date=...):
    return types.SimpleNamespace(
        id=label_id(f"m-{name}"), model_id=label_id("m1"), name=name, display_name=name,
        measure_type="calculated" if expression else "standard",
        default_agg=agg,
        is_additive=(agg in ("sum", "count") and not behavior and not variant
                     and not expression) if additive is None else additive,
        source_column_id=column_id, user_defined_attribute_id=uda_id,
        expression=expression,
        calc_agg_mode="expression_as_written" if expression else None,
        variant_kind=variant,
        variant_of_measure_id=label_id(f"m-{base}") if variant else None,
        variant_n=1 if variant else None, is_invalid=False, invalid_reason=None,
        semi_additive_behavior=behavior, semi_additive_account_column_id=None,
        resolved_date_col_id=label_id("c-date") if variant else None,
        # The default date dimension of a measure, and of every time variant
        # of it (the variants are built on ``total``).
        date_dimension_column_id=(
            (label_id("c-date") if (behavior or variant or name == "total") else None)
            if date is ... else date
        ),
        date_dimension_uda_id=None, resolved_calendar_id=None,
        calendar_model_table_id=None,
    )


DIMENSIONS = [
    _dim("sale_date", label_id("c-date"), "day"),
    _dim("sale_month", label_id("c-month"), "month"),
    _dim("sale_year", label_id("c-year"), "year"),
    _dim("ship_year", label_id("c-ship-year"), "year"),
    _dim("ship_date", label_id("c-ship"), "day"),
    _dim("region", label_id("c-region")),
    _dim("city", label_id("c-city")),
]
MEASURES = [
    _measure("total", "sum", label_id("c-amount")),
    _measure("avg_amount", "avg", label_id("c-amount")),
    _measure("min_amount", "min", label_id("c-amount")),
    _measure("max_amount", "max", label_id("c-amount")),
    _measure("buyers", "count_distinct", label_id("c-customer")),
    _measure("median_amount", "p50", label_id("c-amount")),
    # Backed by a user-defined attribute, not a source column.
    _measure("avg_net", "avg", None, uda_id=_UDA_ID),
    _measure("net_buyers", "count_distinct", None, uda_id=_UDA_ID),
    _measure("closing", "sum", label_id("c-bal"), behavior="last_non_empty"),
    _measure("per_buyer", "sum", None,
             expression='measure("total") / measure("buyers")'),
    _measure("total_lag", "sum", label_id("c-amount"), variant="lag"),
    _measure("total_prior_month", "sum", label_id("c-amount"), variant="prior_month"),
    # Named like its source column, as a pocket stores it.
    _measure("amount", "sum", label_id("c-amount")),
    # Bug-10950: a variant's date is its base measure's default date
    # dimension. ``total`` works from the sale date; ``shipped`` from the ship
    # date; ``undated`` has none. The variant rows of the last two carry the
    # sale date as a stale copy, which is what the earlier date rule read.
    _measure("total_ytd", "sum", label_id("c-amount"), variant="ytd"),
    _measure("shipped", "sum", label_id("c-amount"), date=label_id("c-ship")),
    _measure("shipped_ytd", "sum", label_id("c-amount"), variant="ytd", base="shipped", date=None),
    _measure("shipped_lag", "sum", label_id("c-amount"), variant="lag", base="shipped", date=None),
    _measure("undated", "sum", label_id("c-amount"), date=None),
    _measure("undated_ytd", "sum", label_id("c-amount"), variant="ytd", base="undated", date=None),
    _measure("undated_lag", "sum", label_id("c-amount"), variant="lag", base="undated", date=None),
]
_BY_NAME = {m.name: m for m in MEASURES}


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


class _FakeDB:
    async def execute(self, stmt, params=None, *_args, **_kwargs):
        if isinstance(stmt, TextClause):
            # The matcher's live check that an aggregate's table exists with
            # its declared columns: answered from the tables built below.
            return _Result(_catalogue(str(stmt), params or {}))
        descriptions = getattr(stmt, "column_descriptions", None) or [{}]
        entity = descriptions[0].get("entity")
        if descriptions[0].get("expr") is not entity:
            # A single-column lookup (source id of a touched column): the
            # model has one source, resolved to the default dialect.
            return _Result([])
        if entity is ModelTable:
            return _Result([types.SimpleNamespace(
                id=label_id("t-fact"), model_id=label_id("m1"), physical_name="main.shop_fact",
                alias="shop_fact", table_type="fact", source_id=label_id("s1"),
            )])
        if entity is ModelColumn:
            return _Result([
                types.SimpleNamespace(
                    id=cid, model_table_id=label_id("t-fact"), column_name=name,
                    data_type=dtype,
                )
                for cid, (name, dtype) in _COLUMNS.items()
            ])
        if entity is Measure:
            return _Result(MEASURES)
        if entity is UserDefinedAttribute:
            return _Result([types.SimpleNamespace(
                id=_UDA_ID, model_id=label_id("m1"), table_id=label_id("t-fact"), name="net",
                expression=_UDA_SQL, output_data_type="numeric",
                validated=True, validation_error=None,
            )])
        if entity in (Join, DataSource):
            return _Result([])
        return _Result([])

    async def get(self, model_cls, pk):
        return None


# The sale calendar: its periods (month, day) are built on the sale date, the
# default date dimension of ``total``.
_HIERARCHIES = [{
    "id": label_id("h-sale"), "name": "Sale calendar", "dimension_kind": "time",
    "calendar_type": "standard", "fiscal_year_start_month": None,
    "date_config": {"source_attribute_id": label_id("c-date"),
                    "source_attribute_source": "physical_column"},
    "levels": [
        {"id": label_id("l-year"), "name": "Year", "ordinal": 0, "time_unit": "year",
         "key_attribute_source": "physical_column", "key_attribute_id": label_id("c-year")},
        {"id": label_id("l-month"), "name": "Month", "ordinal": 1, "time_unit": "month",
         "key_attribute_source": "physical_column", "key_attribute_id": label_id("c-month")},
        {"id": label_id("l-day"), "name": "Day", "ordinal": 2, "time_unit": "day",
         "key_attribute_source": "physical_column", "key_attribute_id": label_id("c-date")},
    ],
}, {
    # The ship calendar, built on the ship date.
    "id": label_id("h-ship"), "name": "Ship calendar", "dimension_kind": "time",
    "calendar_type": "standard", "fiscal_year_start_month": None,
    "date_config": {"source_attribute_id": label_id("c-ship"),
                    "source_attribute_source": "physical_column"},
    "levels": [
        {"id": label_id("l-ship-year"), "name": "Year", "ordinal": 0, "time_unit": "year",
         "key_attribute_source": "physical_column", "key_attribute_id": label_id("c-ship-year")},
        {"id": label_id("l-ship-day"), "name": "Day", "ordinal": 1, "time_unit": "day",
         "key_attribute_source": "physical_column", "key_attribute_id": label_id("c-ship")},
    ],
}]


def _shape():
    from src.semantic.snapshot_resolver import DeployedShape

    names = {name for name, _ in _COLUMNS.values()}
    table_id = str(label_id("t-fact"))
    return DeployedShape(
        measures=MEASURES,
        dimensions=DIMENSIONS,
        hidden_column_ids=set(),
        physical_columns_all=names,
        physical_columns_visible=names,
        hierarchy_rows=_HIERARCHIES,
        qualified_column_ids={(table_id, name): str(cid) for cid, (name, _) in _COLUMNS.items()},
        columns_by_id={
            str(cid): {"id": str(cid), "column_name": name, "data_type": dtype, "model_table_id": table_id}
            for cid, (name, dtype) in _COLUMNS.items()
        },
    )


async def _bound(raw_sql: str):
    # A deployed model always carries its deploy epoch (NOT NULL, default 0);
    # the derived route serves only aggregates built for this version and epoch.
    model = types.SimpleNamespace(
        id=label_id("m1"), slug="shop", display_name="shop",
        deployed_version_id="v1", deploy_epoch=0, project=None,
    )
    lq = parse_sql_to_ir(raw_sql, str(label_id("m1")), protocol="jdbc")
    with ExitStack() as stack:
        stack.enter_context(patch(
            "src.semantic.binder._load_model", new=AsyncMock(return_value=model),
        ))
        stack.enter_context(patch(
            "src.semantic.binder.resolve_deployed_shape",
            new=AsyncMock(return_value=_shape()),
        ))
        bound = await bind_query_to_model(lq, AsyncMock(), include_hidden=False)
    db = _FakeDB()
    await attach_fixture_deployed_shape(bound, db)
    bound.deployed_shape.dimensions = DIMENSIONS
    bound.deployed_shape.measures = MEASURES
    bound.deployed_shape.hierarchy_rows = _HIERARCHIES
    return bound, db


# ---------------------------------------------------------------------------
# The inventory: two aggregates and one pocket, built from the source rows.
# ---------------------------------------------------------------------------

_STATS = [
    ("total", "sum", "SUM(amount)"),
    ("total", "count", "COUNT(amount)"),
    ("avg_amount", "avg", "AVG(amount)"),
    ("avg_amount", "sum", "SUM(amount)"),
    ("avg_amount", "count", "COUNT(amount)"),
    ("min_amount", "min", "MIN(amount)"),
    ("max_amount", "max", "MAX(amount)"),
    ("buyers", "count_distinct", "COUNT(DISTINCT customer)"),
    ("avg_net", "avg", f"AVG({_UDA_SQL})"),
    ("net_buyers", "count_distinct", f"COUNT(DISTINCT {_UDA_SQL})"),
    ("closing", "sum", "SUM(bal)"),
]


def _aggregate(agg_id, table, grain):
    return make_aggregate(
        grain,
        [make_agg_col(_BY_NAME[name], stat) for name, stat, _sql in _STATS],
        agg_id=agg_id, physical_table_name=table, target_schema="main",
    )


# Finer than a by-region question, coarser than a by-city-and-month question.
AGG_CITY = _aggregate("agg-city", "agg_region_city", ["region", "city"])
# Coarser than every grouped question.
AGG_TOTAL = _aggregate("agg-total", "agg_grand_total", [])
# Finer than a by-month question; it stores the base sum a variant reads.
AGG_MONTH = _aggregate("agg-month", "agg_month_region", ["sale_month", "region"])
AGGREGATES = [AGG_CITY, AGG_TOTAL, AGG_MONTH]
# Built at the day of the SALE date: its time column is the sale date.
AGG_DAY = make_aggregate(
    ["sale_date", "region"],
    [make_agg_col(_BY_NAME[name], stat) for name, stat, _sql in _STATS]
    + [make_agg_col(_BY_NAME[name], "sum") for name in (
        "shipped", "undated", "shipped_lag", "undated_lag", "total_ytd",
    )],
    agg_id="agg-day", physical_table_name="agg_day_region", target_schema="main",
)

# A pocket built under the source column names, and one built under model field
# names: one column per source column, named after one field that reads it
# (``total`` for ``amount``, ``buyers`` for ``customer``, ``closing`` for
# ``bal``). Both builds exist in the product.
_POCKET_BY_FIELD_SQL = (
    "SELECT sale_date, sale_month, sale_year, ship_year, ship_date, region, "
    "city, amount AS total, customer AS buyers, bal AS closing FROM shop_fact"
)
# The field a column is named after can be a time variant of the measure that
# reads it: the column then holds the base measure's rows under the variant's
# name (seen on a deployed model, where the amount column was stored as the
# percent-change variant).
_POCKET_BY_VARIANT_SQL = (
    "SELECT sale_date, sale_month, region, amount AS total_lag FROM shop_fact"
)


def _pocket(table: str, *, recorded: bool = True):
    """A refreshed pocket. Its record of columns is read back from the table
    it describes, as a refresh reads it back from the target catalogue."""
    held = {}
    if recorded:
        conn = _database()
        try:
            held = pocket_columns(*(
                row[1] for row in conn.execute(f"PRAGMA table_info({table})")
            ))
        finally:
            conn.close()
    return types.SimpleNamespace(
        id=f"pocket-{table}", model_id=label_id("m1"), status="fresh",
        query_fingerprint="fp-shop",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        predicates=[], physical_table_name=table, target_schema=None, **held,
    )


def _database() -> sqlite3.Connection:
    """The source table, and the aggregates and the pocket built from it."""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE shop_fact (sale_date TEXT, sale_month TEXT, region TEXT, "
        "city TEXT, customer TEXT, amount NUMERIC, bal NUMERIC, ship_date TEXT, "
        "sale_year TEXT, ship_year TEXT)"
    )
    conn.executemany(
        "INSERT INTO shop_fact VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(d, d[:7], r, c, cu, a, b, _ship_date(d), d[:4], _ship_date(d)[:4])
         for d, r, c, cu, a, b in ROWS],
    )
    stats = ", ".join(f'{sql} AS "{name}__{stat}"' for name, stat, sql in _STATS)
    conn.execute(
        f"CREATE TABLE agg_region_city AS SELECT region, city, {stats} "
        "FROM shop_fact GROUP BY region, city"
    )
    conn.execute(f"CREATE TABLE agg_grand_total AS SELECT {stats} FROM shop_fact")
    conn.execute(
        f"CREATE TABLE agg_month_region AS SELECT sale_month, region, {stats} "
        "FROM shop_fact GROUP BY sale_month, region"
    )
    # Ordered by the sale date. It stores the base sums a period variant
    # reads, and a ready-made column for each lag variant holding a number no
    # calculation gives, so a read of it cannot go unnoticed.
    conn.execute(
        f"CREATE TABLE agg_day_region AS SELECT sale_date, region, {stats}, "
        'SUM(amount) AS "shipped__sum", SUM(amount) AS "undated__sum", '
        '424242 AS "shipped_lag__sum", 424242 AS "undated_lag__sum", '
        '424242 AS "total_ytd__sum" '
        "FROM shop_fact GROUP BY sale_date, region"
    )
    # A pocket holds the model's fact rows.
    conn.execute("CREATE TABLE pk_shop AS SELECT * FROM shop_fact")
    conn.execute(f"CREATE TABLE pk_shop_fields AS {_POCKET_BY_FIELD_SQL}")
    conn.execute(f"CREATE TABLE pk_shop_variant AS {_POCKET_BY_VARIANT_SQL}")
    return conn


POCKET = _pocket("pk_shop")
POCKET_BY_FIELD = _pocket("pk_shop_fields")
POCKET_BY_VARIANT = _pocket("pk_shop_variant")


def _catalogue(statement: str, params: dict) -> list:
    conn = _database()
    try:
        columns = [
            row[1] for row in conn.execute(
                "SELECT * FROM pragma_table_info(?)", (params.get("table"),),
            )
        ]
    finally:
        conn.close()
    if "information_schema.columns" in statement:
        return columns
    return [1] if columns else []


def _extract_for_sqlite(sql: str) -> str:
    """``EXTRACT(part FROM date)`` (a window variant's period number) written
    with SQLite's ``STRFTIME``; nothing else in the statement changes."""
    formats = {"YEAR": "%Y", "MONTH": "%m", "DAY": "%d"}

    def _swap(node):
        if isinstance(node, exp.Extract):
            return sqlglot.parse_one(
                f"CAST(STRFTIME('{formats[node.this.name.upper()]}', "
                f"{node.expression.sql(dialect='sqlite')}) AS INTEGER)",
                read="sqlite",
            )
        return node

    return sqlglot.parse_one(sql, read="postgres").transform(_swap).sql(dialect="sqlite")


def _run(sql: str) -> list[tuple]:
    conn = _database()
    try:
        from period_test_hierarchy import settled

        try:
            cursor = conn.execute(sql)
        except sqlite3.OperationalError:
            cursor = conn.execute(_extract_for_sqlite(sql))
        _columns, rows = settled(cursor)
    finally:
        conn.close()
    return sorted(
        (tuple(round(v, 6) if isinstance(v, float) else v for v in row)
         for row in rows),
        key=lambda row: [("" if v is None else str(v)) for v in row],
    )


async def _route(raw_sql: str, *, aggregates=(), pocket=None, derived=None):
    """Route through the real router. ``derived`` is an aggregate keyed by an
    inline expression; without one the derived-expression route is not tried."""
    from src.routing.aggregate_matcher import invalidate_canonical_dim_cache

    bound, db = await _bound(raw_sql)
    invalidate_canonical_dim_cache()
    with ExitStack() as stack:
        # The deployed snapshot is the authority for canonical dimensions and
        # for the measures a calculated measure refers to.
        stack.enter_context(patch(
            "src.semantic.snapshot_resolver.resolve_deployed_shape",
            new=AsyncMock(return_value=bound.deployed_shape),
        ))
        stack.enter_context(patch(
            "src.routing.aggregate_matcher.load_active_aggregates",
            new_callable=AsyncMock, return_value=list(aggregates),
        ))
        stack.enter_context(patch(
            "src.routing.aggregate_matcher.load_inactive_aggregates",
            new_callable=AsyncMock, return_value=[],
        ))
        stack.enter_context(patch(
            "src.routing.router.find_best_pocket", new_callable=AsyncMock,
            return_value=PocketMatchResult(pocket=pocket),
        ))
        if derived is None:
            stack.enter_context(patch(
                "src.routing.router._try_derived_exact_route",
                new_callable=AsyncMock, return_value=None,
            ))
        else:
            stack.enter_context(patch(
                "src.semantic.binder.load_active_aggregates",
                new_callable=AsyncMock,
                return_value=[derived(bound)],
            ))
        return await route_query(bound, db)


_FULL_INVENTORY = {"aggregates": AGGREGATES, "pocket": POCKET}

# kind -> (query at a grain no aggregate covers exactly, the known answer).
# Each answer is worked out by hand from ROWS; the comment gives the number a
# roll-up of the stored statistics would have produced instead.
UNCOVERED = {
    "plain minimum": (
        "SELECT sale_month, min_amount FROM shop GROUP BY sale_month",
        [("2025-01", 7), ("2025-02", 2)],
    ),
    "plain maximum": (
        "SELECT sale_month, max_amount FROM shop GROUP BY sale_month",
        [("2025-01", 20), ("2025-02", 100)],
    ),
    # EU buyers are c1 and c2: 2; the sum of the city counts (2 + 1) is 3.
    "count distinct": (
        "SELECT region, buyers FROM shop GROUP BY region",
        [("EU", 2), ("US", 2)],
    ),
    # amount - 1 per row: (9+19+29+99)/4 = 39; from city averages it is 59.
    "average over a user-defined attribute": (
        "SELECT region, avg_net FROM shop GROUP BY region",
        [("EU", 39.0), ("US", 16.0)],
    ),
    "count distinct over a user-defined attribute": (
        "SELECT region, net_buyers FROM shop GROUP BY region",
        [("EU", 4), ("US", 4)],
    ),
    # Both Paris and Rome balances on the last date: 120 + 70 = 190; the
    # stored sum of balances is 340.
    "semi-additive": (
        "SELECT region, closing FROM shop GROUP BY region",
        [("EU", 190), ("US", 43)],
    ),
    # 160 / 2 buyers = 80; from the city rows it would be 60/2 + 100/1.
    "calculated, as written": (
        "SELECT region, per_buyer FROM shop GROUP BY region",
        [("EU", 80.0), ("US", 34.0)],
    ),
    # January total is 10 + 20 + 7 = 37.
    "window variant": (
        "SELECT sale_month, total_lag FROM shop GROUP BY sale_month",
        [("2025-01", None), ("2025-02", 37)],
    ),
    "period variant": (
        "SELECT sale_month, total_prior_month FROM shop GROUP BY sale_month",
        [("2025-01", None), ("2025-02", 37)],
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(UNCOVERED))
async def test_a_grain_no_aggregate_covers_is_computed_from_the_source(kind):
    """A finer aggregate, a coarser aggregate and a pocket all exist. The
    query is still computed from the source, and the number is the one the
    model returns with no aggregate and no pocket at all."""
    raw_sql, expected = UNCOVERED[kind]
    bare = await _route(raw_sql)
    accelerated = await _route(raw_sql, **_FULL_INVENTORY)

    assert bare.route_type == "source"
    assert accelerated.route_type == "source", accelerated.reason
    assert accelerated.aggregate_id is None and accelerated.pocket_id is None
    assert _run(accelerated.rewritten_query) == _run(bare.rewritten_query) == expected


@pytest.mark.asyncio
async def test_an_average_rolls_up_from_the_stored_sum_and_count():
    """Bug-10664: an average is derived exactly from a finer aggregate's
    stored sum and count: (10+20+30+100)/4 = 40, not the average of the city
    averages (60)."""
    raw_sql = "SELECT region, avg_amount FROM shop GROUP BY region"
    bare = await _route(raw_sql)
    accelerated = await _route(raw_sql, **_FULL_INVENTORY)
    assert accelerated.route_type == "aggregate", accelerated.reason
    assert _run(accelerated.rewritten_query) == _run(bare.rewritten_query) == [
        ("EU", 40.0), ("US", 17.0),
    ]


@pytest.mark.asyncio
async def test_a_quantile_is_computed_from_the_source_at_an_uncovered_grain():
    """SQLite has no percentile function, so the proof is the statement: with
    the whole inventory present the router sends the same source statement it
    sends with none."""
    raw_sql = "SELECT region, median_amount FROM shop GROUP BY region"
    bare = await _route(raw_sql)
    accelerated = await _route(raw_sql, **_FULL_INVENTORY)
    assert accelerated.route_type == "source"
    assert accelerated.rewritten_query == bare.rewritten_query
    assert "agg_" not in accelerated.rewritten_query


# kind -> (query whose grain an aggregate stores exactly, the known answer).
COVERED = {
    "plain average": (
        "SELECT region, city, avg_amount FROM shop GROUP BY region, city",
        [("EU", "Paris", 20.0), ("EU", "Rome", 100.0),
         ("US", "Austin", 8.0), ("US", "Boston", 26.0)],
    ),
    "plain minimum": (
        "SELECT region, city, min_amount FROM shop GROUP BY region, city",
        [("EU", "Paris", 10), ("EU", "Rome", 100),
         ("US", "Austin", 7), ("US", "Boston", 2)],
    ),
    "count distinct": (
        "SELECT region, city, buyers FROM shop GROUP BY region, city",
        [("EU", "Paris", 2), ("EU", "Rome", 1),
         ("US", "Austin", 1), ("US", "Boston", 2)],
    ),
    "average over a user-defined attribute": (
        "SELECT region, city, avg_net FROM shop GROUP BY region, city",
        [("EU", "Paris", 19.0), ("EU", "Rome", 99.0),
         ("US", "Austin", 7.0), ("US", "Boston", 25.0)],
    ),
    "plain average, grand total": (
        "SELECT avg_amount FROM shop GROUP BY ()", [(28.5,)],
    ),
    "count distinct, grand total": (
        "SELECT buyers FROM shop GROUP BY ()", [(4,)],
    ),
    # A sum may be rolled up from a finer aggregate.
    "additive sum, rolled up": (
        "SELECT region, total FROM shop GROUP BY region",
        [("EU", 160), ("US", 68)],
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(COVERED))
async def test_an_exactly_covered_grain_is_still_served_from_the_aggregate(kind):
    """Acceleration is kept where it is exact, with the source's number."""
    raw_sql, expected = COVERED[kind]
    bare = await _route(raw_sql)
    accelerated = await _route(raw_sql, **_FULL_INVENTORY)

    assert bare.route_type == "source"
    assert accelerated.route_type == "aggregate", accelerated.reason
    assert _run(accelerated.rewritten_query) == _run(bare.rewritten_query) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_sql", "expected"),
    [
        # A semi-additive rule is never read from a stored sum, even at the
        # aggregate's own grain (stored: Paris 270, Rome 70).
        (
            "SELECT region, city, closing FROM shop GROUP BY region, city",
            [("EU", "Paris", 120), ("EU", "Rome", 70),
             ("US", "Austin", 30), ("US", "Boston", 13)],
        ),
        ("SELECT closing FROM shop GROUP BY ()", [(233,)]),
        (
            "SELECT sale_month, region, total_lag FROM shop "
            "GROUP BY sale_month, region",
            [("2025-01", "EU", None), ("2025-01", "US", None),
             ("2025-02", "EU", 30), ("2025-02", "US", 7)],
        ),
    ],
)
async def test_a_stored_sum_never_stands_in_for_a_period_rule(raw_sql, expected):
    bare = await _route(raw_sql)
    accelerated = await _route(raw_sql, **_FULL_INVENTORY)
    assert accelerated.route_type == "source"
    assert _run(accelerated.rewritten_query) == _run(bare.rewritten_query) == expected


# ---------------------------------------------------------------------------
# The pocket route with an aggregate written around a measure.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_pocket_serves_an_aggregate_over_a_stored_column():
    """Control: the pocket fixture can serve, and returns the source's number."""
    raw_sql = "SELECT region, SUM(amount) FROM shop GROUP BY region"
    bare = await _route(raw_sql)
    accelerated = await _route(raw_sql, pocket=POCKET)
    assert accelerated.route_type == "pocket"
    assert "pk_shop" in accelerated.rewritten_query
    assert (
        _run(accelerated.rewritten_query)
        == _run(bare.rewritten_query)
        == [("EU", 160), ("US", 68)]
    )


_EU_US_SUM = [("EU", 160), ("US", 68)]
_EU_US_AVG = [("EU", 40.0), ("US", 17.0)]
_EU_US_BUYERS = [("EU", 2), ("US", 2)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pocket", "raw_sql", "route", "expected"),
    [
        # Built under source column names: ``amount`` and ``customer`` are
        # held. Bug-11087: a plain measure over a held source column is
        # answered from that stored column, with the source's number.
        (POCKET, "SELECT region, AVG(total) FROM shop GROUP BY region", "pocket", _EU_US_AVG),
        (POCKET, "SELECT region, AVG(avg_amount) FROM shop GROUP BY region", "pocket", _EU_US_AVG),
        (POCKET, "SELECT region, COUNT(DISTINCT buyers) FROM shop GROUP BY region", "pocket", _EU_US_BUYERS),
        (POCKET, "SELECT region, SUM(amount) FROM shop WHERE city = 'Paris' GROUP BY region", "pocket", [("EU", 60)]),
        # Built under field names: ``total`` and ``buyers`` are held. The other
        # plain measures of the same column read that stored column.
        (POCKET_BY_FIELD, "SELECT region, SUM(total) FROM shop GROUP BY region", "pocket", _EU_US_SUM),
        (POCKET_BY_FIELD, "SELECT region, COUNT(DISTINCT buyers) FROM shop GROUP BY region", "pocket", _EU_US_BUYERS),
        (POCKET_BY_FIELD, "SELECT region, SUM(total) FROM shop WHERE city = 'Paris' GROUP BY region", "pocket", [("EU", 60)]),
        (POCKET_BY_FIELD, "SELECT region, SUM(amount) FROM shop GROUP BY region", "pocket", _EU_US_SUM),
        (POCKET_BY_FIELD, "SELECT region, AVG(avg_amount) FROM shop GROUP BY region", "pocket", _EU_US_AVG),
        (POCKET_BY_FIELD, "SELECT region, MAX(max_amount) FROM shop GROUP BY region", "pocket", [("EU", 100), ("US", 50)]),
        # A column named like a time variant holds the base measure's rows, not
        # the comparison: the sum of it would be 228 for 2025-02, not 37.
        (POCKET_BY_VARIANT, "SELECT sale_month, SUM(total_lag) FROM shop GROUP BY sale_month",
         "source", [("2025-01", None), ("2025-02", 37)]),
        # A pocket with no record of its columns proves nothing.
        (_pocket("pk_shop", recorded=False), "SELECT region, SUM(amount) FROM shop GROUP BY region", "source", _EU_US_SUM),
    ],
)
async def test_a_pocket_never_changes_whether_a_statement_is_answered(
    pocket, raw_sql, route, expected,
):
    """The same statement, with and without the pocket: the same answer. The
    pocket serves it only when its table holds every column the statement
    names; before this guard a statement naming any other field of a stored
    column was sent to the pocket and failed there."""
    bare = await _route(raw_sql)
    accelerated = await _route(raw_sql, pocket=pocket)
    assert bare.route_type == "source"
    assert accelerated.route_type == route, accelerated.reason
    assert (pocket.physical_table_name in accelerated.rewritten_query) == (route == "pocket")
    assert _run(accelerated.rewritten_query) == _run(bare.rewritten_query) == expected


@pytest.mark.parametrize(
    ("held", "statement", "proven"),
    [
        (("region", "total"), "SELECT region, SUM(total) FROM shop GROUP BY region", True),
        # An unquoted name is folded to lower case by the pocket's database.
        (("region", "total"), "SELECT Region, SUM(TOTAL) FROM shop GROUP BY Region", True),
        (("region", "Total"), "SELECT region, SUM(Total) FROM shop GROUP BY region", False),
        (("region", "Total"), 'SELECT region, SUM("Total") FROM shop GROUP BY region', True),
        (("region", "total"), 'SELECT region, SUM("Total") FROM shop GROUP BY region', False),
        # An output name is accepted where it names that output, nowhere else.
        (("region", "total"), "SELECT region, SUM(total) AS v FROM shop GROUP BY region ORDER BY v", True),
        (("region", "total"), "SELECT region, SUM(total) AS v FROM shop WHERE v > 1 GROUP BY region", False),
        (("region", "total"), "SELECT region, SUM(total) FROM shop WHERE city = 'Rome' GROUP BY region", False),
        (("region", "total"), "SELECT * FROM shop WHERE region = 'EU'", True),
        (("region", "total"), "SELECT COUNT(*) FROM shop", True),
    ],
)
def test_the_pocket_column_proof(held, statement, proven):
    from src.rewrite.pocket import _column_proof_failure

    pocket = types.SimpleNamespace(**pocket_columns(*held))
    failure = _column_proof_failure(sqlglot.parse_one(statement, read="postgres"), pocket, _NAMES_ONLY)
    assert (failure is None) == proven, failure


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_sql", "expected"),
    [
        (
            "SELECT region, SUM(per_buyer) FROM shop GROUP BY region",
            [("EU", 80.0), ("US", 34.0)],
        ),
        (
            "SELECT sale_month, SUM(total_lag) FROM shop GROUP BY sale_month",
            [("2025-01", None), ("2025-02", 37)],
        ),
        (
            "SELECT sale_month, SUM(total_prior_month) FROM shop GROUP BY sale_month",
            [("2025-01", None), ("2025-02", 37)],
        ),
    ],
)
async def test_the_pocket_never_answers_a_measure_the_model_calculates(
    raw_sql, expected,
):
    """An aggregate written around a calculated measure or a time variant asks
    for the measure's own calculation. The pocket holds fact rows and no such
    column: before this guard the pocket statement named a column the pocket
    does not have. The query is computed from the source, with or without the
    pocket."""
    bare = await _route(raw_sql)
    accelerated = await _route(raw_sql, **_FULL_INVENTORY)
    assert accelerated.route_type == "source"
    assert accelerated.pocket_id is None
    assert "pk_shop" not in accelerated.rewritten_query
    assert _run(accelerated.rewritten_query) == _run(bare.rewritten_query) == expected


# ---------------------------------------------------------------------------
# The derived-expression aggregate route (an aggregate keyed by an inline
# expression, here UPPER(region)).
# ---------------------------------------------------------------------------

_DERIVED_STATS = [
    *_STATS,
    # A column a window-variant aggregate would store under the variant's name.
    ("total_lag", "sum", "SUM(amount)"),
]


def _derived_aggregate(bound):
    from test_derived_exact_serving import _FakeAgg, _FakeAggColumn

    aggregate = _FakeAgg(
        grain_keys=[{
            "expression_fingerprint":
                bound.bound_derived_expressions[0].expression_fingerprint,
            "physical_column": "region_upper",
            "input_column_ids": [label_id("c-region")],
        }],
        columns=[
            _FakeAggColumn(name, stat, f"{name}__{stat}")
            for name, stat, _sql in _DERIVED_STATS
        ],
        physical_table="agg_region_upper", schema="main",
        built_for_version_id="v1", built_for_epoch=0,
    )
    aggregate.model_id = None
    aggregate.target_id = None
    return aggregate


def _run_derived(sql: str) -> list[tuple]:
    """Run on a database that also holds the expression-keyed aggregate."""
    conn = _database()
    try:
        stats = ", ".join(
            f'{expr} AS "{name}__{stat}"' for name, stat, expr in _DERIVED_STATS
        )
        conn.execute(
            f"CREATE TABLE agg_region_upper AS SELECT UPPER(region) AS "
            f"region_upper, {stats} FROM shop_fact GROUP BY UPPER(region)"
        )
        return sorted(conn.execute(sql).fetchall())
    finally:
        conn.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
@pytest.mark.parametrize(
    ("projection", "expected"),
    [
        ("SUM(total) AS v", [("EU", 160), ("US", 68)]),
        ("AVG(avg_amount) AS v", [("EU", 40.0), ("US", 17.0)]),
        ("COUNT(DISTINCT buyers) AS v", [("EU", 2), ("US", 2)]),
    ],
)
async def test_the_derived_route_serves_an_exact_key_with_the_source_number(
    projection, expected,
):
    """Control: the expression-keyed aggregate serves, and returns the number
    the source returns for the same statement."""
    raw_sql = f"SELECT UPPER(region) AS r, {projection} FROM shop GROUP BY UPPER(region)"
    bare = await _route(raw_sql)
    accelerated = await _route(raw_sql, derived=_derived_aggregate)
    assert accelerated.route_type == "aggregate", accelerated.reason
    assert "agg_region_upper" in accelerated.rewritten_query
    assert (
        _run_derived(accelerated.rewritten_query)
        == _run_derived(bare.rewritten_query)
        == expected
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
async def test_the_derived_route_never_reads_a_column_named_as_a_calculation():
    """The source calculates the measure from its formula. A stored column
    under the measure's name is not that calculation."""
    sql = "SELECT UPPER(region) AS r, SUM(per_buyer) AS v FROM shop GROUP BY UPPER(region)"
    without = await _route(sql)
    with_aggregate = await _route(sql, derived=_derived_aggregate)
    assert with_aggregate.route_type == without.route_type == "source"
    assert _run_derived(with_aggregate.rewritten_query) == _run_derived(without.rewritten_query)


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
async def test_an_aggregate_never_changes_the_sum_of_a_closing_balance():
    """Bug-19755: inside SUM a closing balance is the value of each row, also
    beside an expression key. The answer is the sum of the rows, with and
    without an aggregate that stores a column under the measure's name."""
    raw_sql = (
        "SELECT UPPER(region) AS r, SUM(closing) AS v FROM shop "
        "GROUP BY UPPER(region)"
    )
    of_the_rows = _run_derived(
        "SELECT UPPER(region), SUM(bal) FROM shop_fact GROUP BY UPPER(region)"
    )
    assert of_the_rows == [("EU", 340), ("US", 53)]
    for options in ({}, {"derived": _derived_aggregate}):
        decision = await _route(raw_sql, **options)
        assert _run_derived(decision.rewritten_query) == of_the_rows


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
@pytest.mark.parametrize(("measure", "wording"), [("total_lag", "period-variant")])
async def test_the_derived_route_does_not_answer_what_the_source_refuses(
    measure, wording,
):
    """The source route refuses an aggregate written around a measure that has
    no value per fact row, when the statement groups by an inline expression.
    An aggregate that stores a column under that measure's name used to turn
    the refusal into an answer (the stored sum). The outcome is now the same
    with and without the aggregate."""
    from src.ir.logical_query import UnsupportedSQL

    raw_sql = (
        f"SELECT UPPER(region) AS r, SUM({measure}) AS v FROM shop "
        "GROUP BY UPPER(region)"
    )
    with pytest.raises(UnsupportedSQL, match=wording) as without:
        await _route(raw_sql)
    with pytest.raises(UnsupportedSQL, match=wording) as with_aggregate:
        await _route(raw_sql, derived=_derived_aggregate)
    assert str(with_aggregate.value) == str(without.value)


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
async def test_the_derived_route_never_serves_a_bare_measure():
    """A bare measure beside an inline-expression key is not an aggregate the
    exact read can map; it is left to the source route for every kind."""
    for measure in ("closing", "avg_amount", "buyers"):
        raw_sql = (
            f"SELECT UPPER(region) AS r, {measure} AS v FROM shop "
            "GROUP BY UPPER(region)"
        )
        bare = await _route(raw_sql)
        accelerated = await _route(raw_sql, derived=_derived_aggregate)
        assert accelerated.route_type == "source"
        assert accelerated.rewritten_query == bare.rewritten_query


# ---------------------------------------------------------------------------
# Bug-10950 / Bug-10951: an aggregate and a time variant's date.
# ---------------------------------------------------------------------------

_DAY = "SELECT sale_date, region, {m} FROM shop GROUP BY sale_date, region"


@pytest.mark.asyncio
async def test_an_aggregate_never_changes_a_variant_that_works_from_its_time_column():
    """``total`` works from the sale date, the aggregate's own time column.
    With or without the aggregate the year-to-date values are the source's:
    January 30 and 7, then 30 + 130 and 7 + 61."""
    raw_sql = _DAY.format(m="total_ytd")
    bare = await _route(raw_sql)
    accelerated = await _route(raw_sql, aggregates=[AGG_DAY])
    assert bare.route_type == "source"
    # Bug-11016: no aggregate answers a time comparison; the source route
    # calculates it from the model's periods whatever the inventory holds.
    assert accelerated.route_type == "source", accelerated.reason
    assert _run(accelerated.rewritten_query) == _run(bare.rewritten_query) == [
        ("2025-01-31", "EU", 30), ("2025-01-31", "US", 7),
        ("2025-02-28", "EU", 160), ("2025-02-28", "US", 68),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "measure", ["shipped_ytd", "shipped_lag", "undated_ytd", "undated_lag"],
)
async def test_an_aggregate_built_under_another_date_rule_never_answers_a_variant(measure):
    """The aggregate is ordered by the sale date. A variant whose base works
    from the ship date, or has no default date, was calculated over the sale
    date by the earlier rule (the stale copy on its row, or the report's
    date), so this aggregate could answer it. Now the source route refuses the
    statement (the sale date is not the variant's date) and the aggregate must
    not turn that refusal into a number."""
    from src.ir.logical_query import SemanticBindingError

    raw_sql = _DAY.format(m=measure)
    outcomes = []
    for inventory in ({}, {"aggregates": [AGG_DAY]}, {"aggregates": [AGG_DAY], "pocket": POCKET}):
        with pytest.raises(SemanticBindingError) as refused:
            await _route(raw_sql, **inventory)
        outcomes.append(str(refused.value))
    assert len(set(outcomes)) == 1, outcomes
    assert measure in outcomes[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("measure", "expected"),
    [
        # By ship date the months swap: EU ships 130 in January, then 30.
        ("shipped_ytd", [("2025-01-31", "EU", 130), ("2025-01-31", "US", 61),
                         ("2025-02-28", "EU", 160), ("2025-02-28", "US", 68)]),
    ],
)
async def test_a_variant_on_another_date_is_computed_from_the_source(measure, expected):
    """Grouped by its own date the variant is calculated from the source over
    the ship date, whatever the inventory holds."""
    raw_sql = f"SELECT ship_date, region, {measure} FROM shop GROUP BY ship_date, region"
    bare = await _route(raw_sql)
    accelerated = await _route(raw_sql, aggregates=[AGG_DAY, *AGGREGATES], pocket=POCKET)
    assert accelerated.route_type == "source"
    assert accelerated.rewritten_query == bare.rewritten_query
    assert _run(bare.rewritten_query) == expected
