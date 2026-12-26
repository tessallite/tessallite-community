"""Bug-10603 - a source result is never held whole before its size caps apply.

Owner, 2026-10-01: "this is ececution hazard ;try using pagination or
streaming". Snowflake, SQL Server and Spark read every row with ``fetchall()``
and checked ``result.max_rows`` only afterwards. No connector had a byte cap,
so a result of a few very wide rows could fill Core's memory. A composite's
cold operand was buffered whole before the runtime workarea refused it.

Now every connector reads in batches and stops at the row cap or at
``result.max_source_bytes``. A row-aligned composite's cold operand stops at
what staging could admit.

The drivers are fakes that count what was fetched and refuse ``fetchall``.
Test escape: the only cap tests used PostgreSQL and BigQuery, which already
streamed, and every test counted rows, never bytes.
Guard: this file. Tier: T3 (availability of the shared execution path).
"""
from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from shared import source_executor as se
from shared.source_executor import SourceResultTooLargeError, _ResultBudget
from tests.sqlserver_fake import AsyncSqlServerConnection


class _Cursor:
    """DB-API cursor over an endless result; records how much was fetched."""

    def __init__(self, row):
        self.row = row
        self.description = [("a",), ("b",)]
        self.batches = 0

    def execute(self, *_a, **_kw):
        return None

    def fetchall(self):
        raise AssertionError("fetchall() reads the whole result into memory")

    def fetchmany(self, size):
        self.batches += 1
        return [self.row] * size

    def close(self):
        return None


class _Conn:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def close(self):
        return None


@pytest.fixture
def snowflake(monkeypatch):
    def _make(row):
        cursor = _Cursor(row)
        monkeypatch.setattr(se, "_decrypt", lambda _b: {})
        monkeypatch.setattr(se, "_open_snowflake", lambda *a, **k: _Conn(cursor))
        return cursor
    return _make


_CONN = SimpleNamespace(encrypted_credentials=b"", config={}, connection_type="snowflake")


@pytest.mark.asyncio
async def test_row_cap_stops_reading_instead_of_fetching_everything(snowflake):
    cursor = snowflake((1, "x"))
    with pytest.raises(SourceResultTooLargeError, match="12000 rows"):
        await se._execute_snowflake(_CONN, "SELECT 1", budget=_ResultBudget(12_000, None))
    # 12 001 rows need thirteen 1 000-row batches; the result never ends.
    assert cursor.batches == 13


@pytest.mark.asyncio
async def test_byte_cap_refuses_a_few_very_wide_rows(snowflake):
    cursor = snowflake((1, "x" * 1_000_000))  # ~1 MB per row
    with pytest.raises(SourceResultTooLargeError, match="bytes in memory"):
        await se._execute_snowflake(
            _CONN, "SELECT 1", budget=_ResultBudget(100_000, 5_000_000),
        )
    assert cursor.batches == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("wide", [
    ["x" * 1_000_000],                       # an array value
    {"payload": {"inner": "x" * 1_000_000}},  # an object value, nested
])
async def test_byte_cap_counts_what_an_array_or_object_value_holds(snowflake, wide):
    cursor = snowflake((1, wide))  # ~1 MB per row, none of it a plain text value
    with pytest.raises(SourceResultTooLargeError, match="bytes in memory"):
        await se._execute_snowflake(
            _CONN, "SELECT 1", budget=_ResultBudget(100_000, 5_000_000),
        )
    assert cursor.batches == 1


def test_counting_a_nested_value_stops_once_the_budget_is_passed():
    budget = _ResultBudget(None, 100)
    with pytest.raises(SourceResultTooLargeError, match="bytes in memory"):
        budget.add([["x" * 60] * 1_000_000])
    # The million entries were not all walked: the count stopped just past the cap.
    assert budget.bytes < 1_000


@pytest.mark.asyncio
async def test_result_within_both_caps_is_returned_whole(monkeypatch):
    rows = [(i, "v") for i in range(7)]

    class _Finite(_Cursor):
        def fetchmany(self, size):
            self.batches += 1
            out, rows[:] = rows[:size], rows[size:]
            return out

    cursor = _Finite(None)
    monkeypatch.setattr(se, "_decrypt", lambda _b: {})
    monkeypatch.setattr(se, "_open_snowflake", lambda *a, **k: _Conn(cursor))
    out, columns = await se._execute_snowflake(
        _CONN, "SELECT 1", budget=_ResultBudget(7, 10_000),
    )
    assert columns == ["a", "b"]
    assert [r["a"] for r in out] == list(range(7))


@pytest.mark.asyncio
async def test_sql_server_reads_in_batches(monkeypatch):
    class _AsyncCursor(_Cursor):
        async def execute(self, *_a, **_kw):
            return None

        async def fetchall(self):
            raise AssertionError("fetchall() reads the whole result into memory")

        async def fetchmany(self, size):
            return _Cursor.fetchmany(self, size)

        async def close(self):
            return None

    cursor = _AsyncCursor((1, "x"))

    async def _connect(**_kw):
        async def close():
            return None

        return AsyncSqlServerConnection(cursor, on_close=close)

    monkeypatch.setitem(sys.modules, "aioodbc", SimpleNamespace(connect=_connect))
    monkeypatch.setattr(se, "_decrypt", lambda _b: {})
    monkeypatch.setattr(se, "_build_sqlserver_dsn", lambda *_a: "dsn")
    with pytest.raises(SourceResultTooLargeError):
        await se._execute_sqlserver(_CONN, "SELECT 1", budget=_ResultBudget(6_000, None))
    assert cursor.batches == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("connector", [
    "snowflake", "sqlserver", "hadoop_spark", "postgresql", "redshift", "bigquery",
])
@pytest.mark.parametrize("model_timeout", [None, 7])
async def test_routed_query_hands_both_caps_to_the_connector(monkeypatch, connector, model_timeout):
    seen = {}

    async def _executor(conn_obj, sql, *, budget, statement_timeout_seconds=None):
        seen["rows"], seen["bytes"] = budget.max_rows, budget.max_bytes
        seen["timeout"] = statement_timeout_seconds
        return [], []

    async def _routed(conn_obj, sql, *, max_rows, max_bytes, statement_timeout_seconds=None, **_kw):
        seen.update(rows=max_rows, bytes=max_bytes, timeout=statement_timeout_seconds)
        return [], 0, []

    monkeypatch.setitem(se._DISPATCH, connector, _executor)
    monkeypatch.setattr(se, "_execute_pg_routed", _routed)
    monkeypatch.setattr(se, "_execute_bq_routed", _routed)
    monkeypatch.setattr(se, "_guard_unconfigured", lambda _c: None)
    monkeypatch.setattr(se, "_assert_dry_run_read_query", lambda *_a: None)
    conn = SimpleNamespace(connection_type=connector, config={})
    await se.execute_routed_query(
        conn, "SELECT 1", max_rows=10, max_bytes=2_048,
        statement_timeout_seconds=model_timeout,
    )
    assert seen == {"rows": 10, "bytes": 2_048, "timeout": model_timeout}


@pytest.mark.asyncio
@pytest.mark.parametrize("connector", [
    "snowflake", "sqlserver", "hadoop_spark", "databricks", "postgresql", "redshift",
])
async def test_plain_source_read_hands_both_caps_to_the_connector(monkeypatch, connector):
    """Bug-13786: the plain read (raw modelling SQL, previews, member sampling)
    applies the caller's row and byte caps on every connector, as the routed
    read does; it once applied them on BigQuery only."""
    seen = {}

    async def _executor(conn_obj, sql, *, budget=None, **_kw):
        seen["rows"], seen["bytes"] = budget.max_rows, budget.max_bytes
        return [], []

    monkeypatch.setitem(se._DISPATCH, connector, _executor)
    monkeypatch.setattr(se, "_guard_unconfigured", lambda _c: None)
    monkeypatch.setattr(se, "_assert_dry_run_read_query", lambda *_a: None)
    conn = SimpleNamespace(connection_type=connector, config={})
    await se.execute_source_sql(conn, "SELECT 1", tenant_slug="t", max_rows=10, max_bytes=2_048)
    assert seen == {"rows": 10, "bytes": 2_048}


@pytest.mark.asyncio
async def test_dispatcher_applies_the_setting_and_a_narrower_caller_limit(monkeypatch):
    from src.execution import dispatcher

    seen = []

    async def _routed(conn, sql, **kw):
        seen.append(kw["max_bytes"])
        return [], 0, []

    monkeypatch.setattr(dispatcher, "execute_routed_query", _routed)
    monkeypatch.setattr(
        dispatcher, "system_snapshot_get",
        lambda key: {"result.max_rows": 100, "result.max_source_bytes": 1_000}[key],
    )
    await dispatcher.execute_on_connection("SELECT 1", object(), None)
    with dispatcher.source_byte_limit(300):
        await dispatcher.execute_on_connection("SELECT 1", object(), None)
    with dispatcher.source_byte_limit(5_000):  # never wider than the setting
        await dispatcher.execute_on_connection("SELECT 1", object(), None)
    await dispatcher.execute_on_connection("SELECT 1", object(), None)
    assert seen == [1_000, 300, 1_000, 1_000]


def test_max_source_bytes_is_a_registered_system_setting():
    from shared.config.registry import get_def

    assert get_def("result.max_source_bytes", "system").default == 256 * 1024 * 1024


@pytest.mark.asyncio
async def test_cold_operand_read_limit_follows_the_staging_share():
    """The early admission read returns how much one cold operand may hold."""
    from shared.db.runtime_workarea_contracts import request_operand_share
    from src.composition import row_aligned_runtime as row_runtime
    from test_phase3_row_aligned_runtime import (
        _CapacitySession, _admission_limits, _capacity,
    )

    limits = _admission_limits()
    shares = 2
    share_bytes, _ = request_operand_share(limits, shares)
    session = _CapacitySession(_capacity())
    limit = await row_runtime.assert_workarea_admits_cold_operands(
        2, 2, session_factory=lambda: session, limits=limits,
    )
    assert limit == 2 * share_bytes
    assert await row_runtime.assert_workarea_admits_cold_operands(
        0, 2, session_factory=lambda: session, limits=limits,
    ) is None


class _OneRow(_Cursor):
    """A finite result: one row, then the end."""

    def __init__(self, names, row):
        super().__init__(row)
        self.description = [(name,) for name in names]

    def fetchmany(self, size):
        self.batches += 1
        return [self.row] if self.batches == 1 else []


def _sqlserver(monkeypatch, cursor):
    async def close():
        cursor.connection_closed = True

    async def _connect(**_kw):
        return AsyncSqlServerConnection(cursor, on_close=close)

    monkeypatch.setitem(sys.modules, "aioodbc", SimpleNamespace(connect=_connect))
    monkeypatch.setattr(se, "_decrypt", lambda _b: {})
    monkeypatch.setattr(se, "_build_sqlserver_dsn", lambda *_a: "dsn")


class _AsyncRows:
    """aioodbc-style cursor: the given batches, each after ``delay`` seconds."""

    def __init__(self, names, batches, delay=0.0):
        self.description = [(name,) for name in names]
        self._batches = list(batches)
        self.delay = delay
        self.connection_closed = False

    async def execute(self, _sql):
        return None

    async def fetchmany(self, _size):
        import asyncio

        await asyncio.sleep(self.delay)
        return self._batches.pop(0) if self._batches else []

    async def close(self):
        return None


_NAMES, _VALUES = ["x", "x", "x_1"], (10, 20, 30)


@pytest.mark.asyncio
async def test_snowflake_keeps_every_value_when_columns_share_a_name(monkeypatch):
    monkeypatch.setattr(se, "_decrypt", lambda _b: {})
    monkeypatch.setattr(se, "_open_snowflake", lambda *a, **k: _Conn(_OneRow(_NAMES, _VALUES)))
    rows, columns = await se._execute_snowflake(_CONN, "SELECT 1", budget=_ResultBudget(10, None))
    assert columns == ["x", "x_2", "x_1"]
    assert [rows[0][name] for name in columns] == list(_VALUES)


@pytest.mark.asyncio
async def test_sqlserver_keeps_every_value_when_columns_share_a_name(monkeypatch):
    _sqlserver(monkeypatch, _AsyncRows(_NAMES, [[_VALUES]]))
    rows, columns = await se._execute_sqlserver(_CONN, "SELECT 1", budget=_ResultBudget(10, None))
    assert columns == ["x", "x_2", "x_1"]
    assert [rows[0][name] for name in columns] == list(_VALUES)


@pytest.mark.asyncio
@pytest.mark.parametrize("batches, delay", [
    ([[(1,)]], 0.5),                 # one stalled fetch
    ([[(1,)]] * 6, 0.05),            # many quick fetches that add up past the deadline
])
async def test_sqlserver_timeout_covers_reading_the_rows(monkeypatch, batches, delay):
    from shared.source_executor import QueryTimeoutError

    cursor = _AsyncRows(["a"], batches, delay=delay)
    _sqlserver(monkeypatch, cursor)
    with pytest.raises(QueryTimeoutError):
        await se._execute_sqlserver(_CONN, "SELECT 1", statement_timeout_seconds=0.2)
    assert cursor.connection_closed
