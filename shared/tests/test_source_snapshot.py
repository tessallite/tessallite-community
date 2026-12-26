"""Pre-render historical source reads: planning, rendering, proof, and business values."""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
import sqlglot
from sqlglot import exp

import shared.source_executor as source_executor
from shared.semantic.materialization_plan import (
    MaterializationPlan,
    render_materialization_plan,
)
from shared.source_snapshot import (
    SourceMoment,
    prove_canonical_source_snapshot,
    prove_historical_read_tables,
    read_source_clock,
)
from shared.tests.historical_reads import (
    checked_source_query,
    install_source_catalogue,
    physical_reads,
    read_instant,
)

T1 = datetime(2026, 12, 14, 10, 0, 0, 123456, tzinfo=timezone.utc)


class _TemporalSource:
    """In-memory temporal source facade with distinguishable states at T1 and T2.

    Evaluates clock reads, historical-read probes, and rendered queries: every
    table carrying a historical clause reads its snapshot at that instant; an
    unpinned read sees the latest state (T2).
    """

    def __init__(self, clock, refuse: str | None = None):
        self.clock = clock
        self.refuse = refuse
        self.sql: list[str] = []
        self.refused = False

    async def fetch_one(self, sql: str):
        self.sql.append(sql)
        if "source_now" in sql.lower():
            return {"SOURCE_NOW": self.clock}
        if self.refuse and sqlglot.parse_one(sql, read="bigquery").find(exp.Table).name == self.refuse:
            self.refused = True
            raise RuntimeError("historical read not available for this table")
        return None


def _check_probes(source, expected):
    observed = []
    for sql in source.sql:
        probe = sqlglot.parse_one(sql, read="bigquery")
        if not probe.find(exp.Table):
            continue
        assert isinstance(probe, exp.Select)
        assert probe.args["limit"].expression.to_py() == 0
        table, = physical_reads(probe)
        assert read_instant(table) == T1
        observed.append(tuple(part.name for part in table.parts))
    assert sorted(observed) == sorted(expected)


def _execute_temporal_query(query: exp.Query) -> list[tuple]:
    """Execute the observed reads against two distinguishable source states."""
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE orders_t1 (k INTEGER, amount INTEGER);
        INSERT INTO orders_t1 VALUES (1, 100), (2, 50);
        CREATE TABLE orders_t2 (k INTEGER, amount INTEGER);
        INSERT INTO orders_t2 VALUES (1, 900), (2, 50), (3, 400);

        CREATE TABLE customers_t1 (k INTEGER, region TEXT);
        INSERT INTO customers_t1 VALUES (1, 'EMEA'), (2, 'EMEA');
        CREATE TABLE customers_t2 (k INTEGER, region TEXT);
        INSERT INTO customers_t2 VALUES (1, 'EMEA'), (2, 'EMEA'), (3, 'EMEA');

        CREATE TABLE active_t1 (k INTEGER);
        INSERT INTO active_t1 VALUES (1), (2);
        CREATE TABLE active_t2 (k INTEGER);
        INSERT INTO active_t2 VALUES (1), (2), (3);
        """
    )

    for table in list(physical_reads(query)):
        state = "t1" if read_instant(table) == T1 else "t2"
        backing = f"{table.name.lower()}_{state}"
        table.set("catalog", None)
        table.set("db", None)
        table.set("this", exp.Identifier(this=backing, quoted=False))
        table.set("version", None)
        table.set("when", None)

    sqlite_sql = query.sql(dialect="sqlite")
    try:
        return conn.execute(sqlite_sql).fetchall()
    finally:
        conn.close()


@pytest.fixture
def source(monkeypatch):
    def install(clock=T1, refuse=None, view=None):
        fake = _TemporalSource(clock, refuse)

        @asynccontextmanager
        async def _open(_connection, *, purpose, tenant_session=None, **_):
            assert purpose
            yield fake

        monkeypatch.setattr(source_executor, "open_source_connection", _open)
        install_source_catalogue(monkeypatch, view=view)
        return fake

    return install


@pytest.mark.asyncio
@pytest.mark.parametrize("cross_db", [False, True])
async def test_historical_build_returns_earlier_state_across_joined_and_nested_reads(
    source, cross_db,
):
    """A governed build with multiple source tables, a CTE, a join, a nested
    subquery and a calculated aggregate pins every read before rendering once
    and returns the historical business values at T1 rather than current T2."""
    fake = source(clock=T1)
    canonical_select = (
        'WITH recent AS (SELECT "k", "amount" FROM "p"."d"."orders") '
        'SELECT "c"."region", SUM("r"."amount") * 2 AS "double_total" '
        'FROM "p"."d"."customers" AS "c" '
        'JOIN recent AS "r" ON "c"."k" = "r"."k" '
        'WHERE "c"."k" IN (SELECT "k" FROM "p"."d"."active") '
        'GROUP BY "c"."region"'
    )

    proven = await prove_canonical_source_snapshot(
        canonical_select,
        connection=object(),
        connector="bigquery",
        tenant_session=None,
        purpose="aggregate_materialise",
    )
    assert proven == SourceMoment(T1)

    if cross_db:
        plan = MaterializationPlan(
            drop_sql='DROP TABLE IF EXISTS "agg"."out"',
            create_sql='CREATE TABLE "agg"."out" ("region" TEXT, "double_total" BIGINT)',
            select_sql=canonical_select,
            historical_read_as_of=proven,
        )
        rendered = render_materialization_plan(
            plan, target_connector="postgresql", source_connector="bigquery",
        )
        executable = rendered.select_sql
    else:
        plan = MaterializationPlan(
            drop_sql='DROP TABLE IF EXISTS "p"."agg"."out"',
            create_sql=f'CREATE TABLE "p"."agg"."out" AS {canonical_select}',
            historical_read_as_of=proven,
        )
        rendered = render_materialization_plan(plan, target_connector="bigquery")
        (executable,) = rendered.statements

    assert rendered.proven_as_of == T1
    assert executable is not None
    relations = {("p", "d", name) for name in ("orders", "customers", "active")}
    query = checked_source_query(executable, "bigquery", relations, T1)
    _check_probes(fake, relations)
    assert _execute_temporal_query(query) == [("EMEA", 300)]


@pytest.mark.asyncio
async def test_snowflake_materialization_plan_pins_before_render_and_leaves_drop_untouched(source):
    source(clock=T1.astimezone(timezone(timedelta(hours=2))))
    canonical_select = 'SELECT "o"."region" FROM "DB"."SALES"."ORDERS" AS "o"'

    proven = await prove_canonical_source_snapshot(
        canonical_select,
        connection=object(),
        connector="snowflake",
        tenant_session=None,
        purpose="aggregate_refresh",
    )
    assert proven == SourceMoment(T1) and proven.instant.utcoffset() == timedelta(0)

    rendered = render_materialization_plan(
        MaterializationPlan(
            drop_sql='DROP TABLE IF EXISTS "DB"."AGG"."T1"',
            create_sql=f'CREATE TABLE "DB"."AGG"."T1" AS {canonical_select}',
            historical_read_as_of=proven,
        ),
        target_connector="snowflake",
    )

    assert rendered.proven_as_of == T1
    drop_sql, create_sql = rendered.statements
    drop = sqlglot.parse_one(drop_sql, read="snowflake")
    assert isinstance(drop, exp.Drop) and drop.args["exists"]
    assert [part.name for part in drop.this.parts] == ["DB", "AGG", "T1"]
    assert not drop.find(exp.Version, exp.HistoricalData, exp.Query)
    create = sqlglot.parse_one(create_sql, read="snowflake")
    assert isinstance(create, exp.Create) and create.this == drop.this
    checked_source_query(create_sql, "snowflake", {("DB", "SALES", "ORDERS")}, T1)


@pytest.mark.parametrize(
    ("connector", "canonical_sql", "clock", "refuse"),
    [
        # A view or a table without retained history refuses its historical read.
        (
            "bigquery",
            'SELECT "c"."region", SUM("o"."amount") * 2 AS "double_total" '
            'FROM "p"."d"."customers" AS "c" JOIN "p"."d"."orders" AS "o" ON "c"."k" = "o"."k" '
            'GROUP BY "c"."region"',
            T1,
            "orders",
        ),
        # A clock without a time zone cannot name an instant.
        ("databricks", 'SELECT "a" FROM "c"."s"."t"', datetime(2026, 12, 14, 10, 0), None),
        # A statement that already chooses its own moment is not repinned.
        (
            "bigquery",
            'SELECT "a" FROM "p"."d"."t" FOR SYSTEM_TIME AS OF CURRENT_TIMESTAMP()',
            T1,
            None,
        ),
        # A table function is a read the pin cannot cover.
        ("snowflake", "SELECT * FROM TABLE(GENERATOR(ROWCOUNT => 3))", T1, None),
        # Connectors without native historical reads perform no clock/probe I/O.
        ("postgresql", 'SELECT "a" FROM "s"."t"', T1, None),
        ("redshift", 'SELECT "a" FROM "s"."t"', T1, None),
        ("hadoop_spark", 'SELECT "a" FROM "s"."t"', T1, None),
    ],
)
@pytest.mark.asyncio
async def test_unprovable_historical_build_runs_unpinned_and_proves_nothing(
    source, connector, canonical_sql, clock, refuse,
):
    fake = source(clock=clock, refuse=refuse)

    proven = await prove_canonical_source_snapshot(
        canonical_sql,
        connection=object(),
        connector=connector,
        tenant_session=None,
        purpose="aggregate_refresh",
    )

    assert proven is None
    if connector in ("postgresql", "redshift", "hadoop_spark"):
        assert fake.sql == []

    if refuse == "orders":
        assert fake.refused
        rendered = render_materialization_plan(
            MaterializationPlan(
                drop_sql='DROP TABLE IF EXISTS "p"."agg"."out"',
                create_sql=f'CREATE TABLE "p"."agg"."out" AS {canonical_sql}',
                historical_read_as_of=proven,
            ),
            target_connector="bigquery",
        )
        assert rendered.proven_as_of is None
        query = checked_source_query(
            rendered.statements[0], "bigquery", {("p", "d", "customers"), ("p", "d", "orders")}, None,
        )
        assert _execute_temporal_query(query) == [("EMEA", 2700)]


@pytest.mark.asyncio
async def test_structured_clock_and_table_proof_support_governed_router_builds(source):
    fake = source(clock=T1)

    instant = await read_source_clock(
        connection=object(), connector="bigquery", tenant_session=None, purpose="pocket_refresh",
    )
    assert instant == T1

    assert await prove_historical_read_tables(
        [("p", "d", "orders"), ("p", "d", "customers")],
        instant=instant,
        connection=object(),
        connector="bigquery",
        tenant_session=None,
        purpose="pocket_refresh",
    )
    _check_probes(fake, {("p", "d", "orders"), ("p", "d", "customers")})

    rejected = source(clock=T1, refuse="customers")
    assert not await prove_historical_read_tables(
        [("p", "d", "orders"), ("p", "d", "customers")],
        instant=T1,
        connection=object(),
        connector="bigquery",
        tenant_session=None,
        purpose="pocket_refresh",
    )
    assert rejected.refused


@pytest.mark.asyncio
async def test_a_bigquery_view_proves_no_moment(source):
    """BigQuery accepts FOR SYSTEM_TIME AS OF on a view and returns its current
    rows, so the zero-row probe alone would record a moment the build did not
    read (Bug-19614)."""
    arguments = {"connection": object(), "connector": "bigquery", "tenant_session": None}
    build = 'SELECT "o"."k" FROM "p"."d"."orders" AS "o" JOIN "p"."d"."customers" AS "c" ON "o"."k" = "c"."k"'
    for view, proven in ((None, SourceMoment(T1)), ("customers", None)):
        source(view=view)
        assert await prove_canonical_source_snapshot(build, purpose="aggregate_refresh", **arguments) == proven
        assert await prove_historical_read_tables(
            [("p", "d", "orders"), ("p", "d", "customers")], instant=T1, purpose="pocket_refresh", **arguments,
        ) == proven


class _CommitSource:
    """A Databricks source: a table is readable only up to its last commit."""

    def __init__(self, commits, *, changed_with_the_clock=None):
        self.commits = {name: list(times) for name, times in commits.items()}
        self.changed_with_the_clock = changed_with_the_clock

    async def fetch_one(self, sql: str):
        if "source_now" in sql.lower():
            if self.changed_with_the_clock:
                self.commits[self.changed_with_the_clock].append(T1)
            return {"source_now": T1}
        statement = sqlglot.parse_one(sql, read="databricks")
        table = statement.find(exp.Table)
        times = self.commits[table.name]
        if statement.find(exp.Describe):
            if not times:
                raise RuntimeError("DESCRIBE HISTORY is only supported for Delta tables")
            return {"version": len(times) - 1, "timestamp": times[-1]}
        if read_instant(table) > times[-1]:
            raise RuntimeError("DELTA_TIMESTAMP_GREATER_THAN_COMMIT")
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize(("customers", "changed_with_the_clock", "provable"), [
    ([T1 - timedelta(days=90)], None, True),
    # Changed between the two readings of the history: no single moment was observed.
    ([T1 - timedelta(days=90)], "customers", False),
    # A commit stamped after the source clock.
    ([T1 + timedelta(seconds=1)], None, False),
    # A view, a table that is not Delta, or no right to read its history.
    ([], None, False),
])
async def test_databricks_reads_each_table_at_its_last_commit(
    monkeypatch, customers, changed_with_the_clock, provable,
):
    """Databricks refuses a moment after a table's last commit, so the build
    reads every table at its own last commit and records the moment at which
    all of those were current (Bug-19699)."""
    source = _CommitSource(
        {"orders": [T1 - timedelta(days=1), T1 - timedelta(seconds=9)], "customers": customers},
        changed_with_the_clock=changed_with_the_clock,
    )

    @asynccontextmanager
    async def _open(_connection, *, purpose, tenant_session=None, **_):
        yield source

    monkeypatch.setattr(source_executor, "open_source_connection", _open)
    arguments = {"connection": object(), "connector": "databricks", "tenant_session": None}
    orders, clients = ("c", "s", "orders"), ("c", "s", "customers")
    build = 'SELECT "o"."k" FROM "c"."s"."orders" AS "o" JOIN "c"."s"."customers" AS "c" ON "o"."k" = "c"."k"'
    expected = SourceMoment(
        T1, {orders: T1 - timedelta(seconds=9), clients: customers[0]},
    ) if provable else None

    proven = await prove_canonical_source_snapshot(build, purpose="aggregate_refresh", **arguments)
    assert proven == expected
    # The proof names the clock it read itself, not the earlier one it was given.
    assert await prove_historical_read_tables(
        [orders, clients], instant=T1 - timedelta(seconds=3), purpose="pocket_refresh", **arguments,
    ) == expected

    rendered = render_materialization_plan(
        MaterializationPlan(
            drop_sql='DROP TABLE IF EXISTS "c"."agg"."out"',
            create_sql=f'CREATE TABLE "c"."agg"."out" AS {build}', historical_read_as_of=proven,
        ),
        target_connector="databricks",
    )
    assert rendered.proven_as_of == (T1 if provable else None)
    reads = physical_reads(sqlglot.parse_one(rendered.statements[-1], read="databricks").expression)
    assert {tuple(part.name for part in table.parts): read_instant(table) for table in reads} == (
        expected.table_commits if provable else {orders: None, clients: None}
    )
