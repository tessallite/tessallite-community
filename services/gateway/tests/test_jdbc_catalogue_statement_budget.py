"""A JDBC catalogue statement is bounded in time and memory.

The gateway answers metadata statements from its in-memory catalogue. One
statement from any signed-in user must not freeze or exhaust the gateway: it
runs off the event loop on the catalogue's own workers, which ordinary queries
never wait for; it stops at its deadline (counted from admission) or on a
CancelRequest, through translation, SQLite, the Python functions it calls and
the conversion of its result; and it cannot build a result, series, array or
value beyond its row, byte and element limits.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

import src.jdbc.catalogue as catalogue_module
import src.jdbc.server as jdbc_server
from src.jdbc import catalogue_functions as fns
from src.jdbc import protocol as proto
from src.jdbc.catalogue import CatalogueDB, CatalogueQueryError

from test_jdbc_protocol_fidelity_h14 import _backend_frames, _FakeWriter, _make_server

# Billions of combinations: never finishes within any test deadline.
_CROSS_JOIN = "SELECT count(*) FROM pg_type a, pg_type b, pg_type c"
_TIMEOUT = "canceling statement due to statement timeout"
_CANCELLED = "canceling statement due to user request"


@pytest.fixture()
def cat():
    catalogue = CatalogueDB(model_names=[], table_columns={})
    yield catalogue
    catalogue.close()


def test_backtracking_pattern_is_answered_at_once(cat):
    """Each extra 'a' doubles a backtracking engine's work: 26 took 12 s."""
    started = time.monotonic()
    _cols, rows = cat.execute(
        "SELECT nspname FROM pg_namespace WHERE '" + "a" * 27 + "!' ~ '(a+)+$'",
    )
    assert rows == []
    assert time.monotonic() - started < 2


def test_statement_stops_at_its_deadline(cat):
    started = time.monotonic()
    with pytest.raises(CatalogueQueryError) as info:
        cat.execute(_CROSS_JOIN, deadline=time.monotonic() + 0.3)
    assert (str(info.value), info.value.sqlstate) == (_TIMEOUT, "57014")
    assert time.monotonic() - started < 5


def test_statement_stops_when_cancelled(cat):
    cancel = threading.Event()
    timer = threading.Timer(0.3, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(CatalogueQueryError) as info:
            cat.execute(_CROSS_JOIN, deadline=time.monotonic() + 60, cancel=cancel)
    finally:
        timer.cancel()
    assert (str(info.value), info.value.sqlstate) == (_CANCELLED, "57014")
    assert time.monotonic() - started < 5


def test_deadline_covers_translation_and_result_conversion(cat, monkeypatch):
    """A deterministic clock: translation, then conversion, each use up the
    statement's deadline; neither restarts it and no result is returned."""
    now = [1000.0]
    monkeypatch.setattr(catalogue_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    sql = "SELECT nspname FROM pg_namespace"

    with pytest.raises(CatalogueQueryError) as info:
        cat.execute(sql, deadline=now[0] - 1)
    assert (str(info.value), info.value.sqlstate) == (_TIMEOUT, "57014")
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(CatalogueQueryError) as info:
        cat.execute(sql, deadline=now[0] + 60, cancel=cancelled)
    assert (str(info.value), info.value.sqlstate) == (_CANCELLED, "57014")

    translate = catalogue_module._catalogue_sql.translate

    def slow_translate(*args, **kwargs):
        now[0] += 10
        return translate(*args, **kwargs)

    monkeypatch.setattr(catalogue_module._catalogue_sql, "translate", slow_translate)
    with pytest.raises(CatalogueQueryError) as info:
        cat.execute(sql, deadline=now[0] + 5)
    assert (str(info.value), info.value.sqlstate) == (_TIMEOUT, "57014")
    monkeypatch.setattr(catalogue_module._catalogue_sql, "translate", translate)

    convert = cat._convert_output

    def slow_converter(oid):
        inner = convert(oid)

        def converted(value):
            now[0] += 10
            return inner(value)

        return converted

    monkeypatch.setattr(cat, "_convert_output", slow_converter)
    with pytest.raises(CatalogueQueryError) as info:
        cat.execute(sql, deadline=now[0] + 5)
    assert (str(info.value), info.value.sqlstate) == (_TIMEOUT, "57014")


def test_function_loops_stop_with_the_statement():
    """Regular-expression compilation and array parsing call the statement's
    check as they go, so a cancel or deadline stops them mid-way, including
    a repeat whose body emits no automaton state."""
    calls = []

    def stop():
        calls.append(1)
        if len(calls) > 3:
            raise fns.CatalogueFunctionError(_CANCELLED, sqlstate="57014")

    fns.set_statement_check(stop)
    try:
        with pytest.raises(fns.CatalogueFunctionError) as info:
            fns.pg_regex_match("abc", "x{700}y", 0)
        assert info.value.sqlstate == "57014"
        calls.clear()
        with pytest.raises(fns.CatalogueFunctionError) as info:
            fns.pg_regex_match("abc", "(()){5000}", 0)
        assert info.value.sqlstate == "57014"
        calls.clear()
        with pytest.raises(fns.CatalogueFunctionError) as info:
            fns.parse_array("{" + ",".join(["1"] * 20000) + "}")
        assert info.value.sqlstate == "57014"
    finally:
        fns.set_statement_check(None)
    assert fns.pg_regex_match("abc", "b", 0) == 1
    # Without a stop, such a repeat is bounded by the compile ceiling; empty
    # groups, repeated or not, still match as zero-width.
    with pytest.raises(fns.CatalogueFunctionError) as info:
        fns.pg_regex_match("abc", "(()){2000000}", 0)
    assert info.value.sqlstate == "2201B"
    assert fns.pg_regex_match("ab", "^a(()){50}b$", 0) == 1
    assert fns.pg_regex_match("abc", "^(?:b){0}a(){3}b", 0) == 1


class _CountingConnection:
    """The catalogue's SQLite handle, counting the result rows read from it."""

    def __init__(self, conn):
        self._conn = conn
        self.read = 0

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def execute(self, statement):
        cursor = self._conn.execute(statement)
        outer = self

        class _Cursor:
            description = cursor.description

            def __iter__(self):
                for row in cursor:
                    outer.read += 1
                    yield row

        return _Cursor()


def test_result_over_the_row_cap_or_byte_ceiling_is_refused(cat, monkeypatch):
    counting = _CountingConnection(cat._conn)
    monkeypatch.setattr(cat, "_conn", counting)
    with pytest.raises(CatalogueQueryError) as info:
        cat.execute("SELECT typname FROM pg_type", max_rows=5)
    assert info.value.sqlstate == "54000"
    assert counting.read == 6  # refused at the first row past the cap
    _cols, rows = cat.execute("SELECT typname FROM pg_type LIMIT 5", max_rows=5)
    assert len(rows) == 5

    # Few rows, each small, but together over the byte ceiling (a row costs
    # its values, a length word per field and its DataRow framing).
    counting.read = 0
    with pytest.raises(CatalogueQueryError) as info:
        cat.execute("SELECT typname FROM pg_type LIMIT 5", max_bytes=40)
    assert info.value.sqlstate == "54000"
    assert "byte ceiling" in str(info.value)
    assert counting.read == 3  # refused at the row that passes the ceiling
    # A NULL is no value but still a field of the row: 'int4' and a NULL cost
    # 7 (row) + 4 + 4 ('int4') + 4 (the NULL's length word) = 19 bytes.
    with_null = "SELECT typname, NULL AS n FROM pg_type WHERE typname = 'int4'"
    with pytest.raises(CatalogueQueryError) as info:
        cat.execute(with_null, max_bytes=18)
    assert info.value.sqlstate == "54000"
    assert cat.execute(with_null, max_bytes=19)[1] == [["int4", None]]
    _cols, rows = cat.execute(
        "SELECT typname FROM pg_type WHERE typname = 'int4'", max_bytes=40)
    assert rows == [["int4"]]


def test_series_and_array_sizes_are_bounded(cat, monkeypatch):
    with pytest.raises(CatalogueQueryError) as info:
        cat.evaluate_constant_select(
            "SELECT s.i FROM pg_catalog.generate_series(1, 2000000000) AS s(i)")
    assert info.value.sqlstate == "54000"
    assert "generate_series" in str(info.value)

    monkeypatch.setattr(fns, "MAX_SET_ELEMENTS", 3)
    with pytest.raises(CatalogueQueryError) as info:
        cat.execute("SELECT array_agg(typname) FROM pg_type")
    assert info.value.sqlstate == "54000"
    assert "array_agg" in str(info.value)
    # Each operand fits; the concatenation does not. At the limit it does.
    with pytest.raises(fns.CatalogueFunctionError) as info:
        fns.pg_array_cat("{1,2}", "{3,4}", 1, 1)
    assert info.value.sqlstate == "54000"
    assert fns.pg_array_cat("{1,2}", "{3}", 1, 1) == "{1,2,3}"

    # One value of 12 bytes is kept; the array it makes, quoted, is 16.
    monkeypatch.setattr(fns, "MAX_VALUE_BYTES", 14)
    with pytest.raises(CatalogueQueryError) as info:
        cat.execute(
            "SELECT array_agg(nspname || ' x') FROM pg_namespace "
            "WHERE nspname = 'pg_catalog'")
    assert info.value.sqlstate == "54000"
    assert "array_agg" in str(info.value)

    # Combined values are measured in UTF-8 bytes as written (braces,
    # separators, quotes and escapes) and refused before they are built;
    # a value of exactly the limit is kept.
    monkeypatch.setattr(fns, "MAX_VALUE_BYTES", 8)
    for build in (
        lambda: fns.format_array(["éééé"]),            # {éééé}: 10 bytes
        lambda: fns.format_array(['a"bc']),            # {"a\"bc"}: 9
        lambda: fns.pg_array_cat("{ab}", "{cd,e}", 1, 1),
        lambda: fns.array_to_string("{éé,éé}", "-"),   # éé-éé: 9
        lambda: fns.pg_series_json(10, 13),            # [10, 11, 12, 13]: 16
        lambda: fns.pg_array_json("{abc,de}"),         # ["abc", "de"]: 13
    ):
        with pytest.raises(fns.CatalogueFunctionError) as info:
            build()
        assert info.value.sqlstate == "54000"
    assert fns.format_array(["ééé"]) == "{ééé}"
    assert fns.format_array(['a"b']) == '{"a\\"b"}'
    assert fns.pg_array_cat("{ab}", "{cd}", 1, 1) == "{ab,cd}"
    assert fns.array_to_string("{éé,é}", "--") == "éé--é"
    assert fns.pg_series_json(10, 11) == "[10, 11]"
    assert fns.pg_array_json("{ab}") == '["ab"]'
    aggregate = fns.PgArrayAgg()
    aggregate.step("ab")
    aggregate.step("cd")
    with pytest.raises(fns.CatalogueFunctionError) as info:
        aggregate.step("é")  # {ab,cd,é}: 10, refused before it is kept
    assert info.value.sqlstate == "54000"
    assert aggregate.finalize() == "{ab,cd}"
    monkeypatch.setattr(fns, "MAX_VALUE_BYTES", 14)

    # SQLite's own value limit is a resource refusal too, and the catalogue
    # serves the next statement.
    cat._conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 12)
    with pytest.raises(CatalogueQueryError) as info:
        cat.execute(
            "SELECT nspname || nspname FROM pg_namespace WHERE nspname = 'pg_catalog'")
    assert info.value.sqlstate == "54000"
    cat._conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1 << 20)
    _cols, rows = cat.execute(
        "SELECT nspname || nspname FROM pg_namespace WHERE nspname = 'pg_catalog'")
    assert rows == [["pg_catalogpg_catalog"]]


@pytest.fixture()
def server(monkeypatch):
    srv = jdbc_server.PGWireServer()
    srv._catalogue = CatalogueDB(model_names=[], table_columns={})

    async def current(*_args, **_kwargs):
        return True

    monkeypatch.setattr(srv, "_refresh_catalogue_if_stale", current)
    yield srv
    srv._catalogue.close()


async def test_slow_statement_neither_blocks_the_loop_nor_outlives_its_deadline(
        server, monkeypatch):
    monkeypatch.setattr(jdbc_server, "system_snapshot_get", lambda _key: 0.5)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticking = asyncio.create_task(ticker())
    try:
        _cols, _rows, err = await server._execute_for_extended(_CROSS_JOIN)
    finally:
        ticking.cancel()
    assert err == (f"Catalogue query failed: {_TIMEOUT}", "57014")
    assert ticks >= 10


async def test_cancel_request_stops_a_running_statement(server, monkeypatch):
    monkeypatch.setattr(jdbc_server, "system_snapshot_get", lambda _key: 60)
    running = asyncio.create_task(server._execute_for_extended(_CROSS_JOIN))
    key = (server._pid, server._cancel_secret)
    for _ in range(500):
        if key in jdbc_server._inflight_tasks:
            break
        await asyncio.sleep(0.01)
    started = time.monotonic()
    jdbc_server._inflight_tasks[key].cancel()  # what a CancelRequest does
    _cols, _rows, err = await running
    assert err == (f"Catalogue query failed: {_CANCELLED}", "57014")
    assert time.monotonic() - started < 5
    # The cancelled statement has stopped: the catalogue serves the next one.
    _cols, rows, err = await server._execute_for_extended(
        "SELECT nspname FROM pg_namespace WHERE nspname ~ '^pg_c'")
    assert err is None and [row[0] for row in rows] == ["pg_catalog"]


@pytest.fixture()
def busy_pool(monkeypatch):
    """The catalogue pool with its only worker held by other work; calling
    the fixture's value frees the worker and waits for the queue to drain.
    ``pool.handed`` counts the statements handed to the pool."""
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    release = threading.Event()
    pool.submit(release.wait)
    submit = pool.submit
    pool.handed = 0

    def counted(*args, **kwargs):
        pool.handed += 1
        return submit(*args, **kwargs)

    monkeypatch.setattr(pool, "submit", counted)
    monkeypatch.setattr(jdbc_server, "_CATALOGUE_EXECUTOR", pool)
    monkeypatch.setattr(jdbc_server, "_CATALOGUE_WORKERS", 1)

    def drain():
        release.set()
        submit(lambda: None).result()

    yield drain
    drain()
    pool.shutdown(wait=True)


async def test_ordinary_query_never_waits_for_a_catalogue_worker(monkeypatch, busy_pool):
    calls = []
    srv = _make_server(monkeypatch, calls, ["region", "revenue"], [["EMEA", "500"]])
    srv._catalogue = CatalogueDB(model_names=[], table_columns={})
    try:
        _cols, rows, err = await asyncio.wait_for(
            srv._execute_for_extended("SELECT region, revenue FROM modelx"), 5)
        assert err is None and rows == [["EMEA", "500"]]

        writer = _FakeWriter()
        await asyncio.wait_for(
            srv._handle_query("SELECT region, revenue FROM modelx", writer), 5)
        kinds = [kind for kind, _ in _backend_frames(writer.payload)]
        assert "E" not in kinds and kinds[-2:] == ["C", "Z"]
        assert len(calls) == 2
    finally:
        srv._catalogue.close()


@pytest.mark.parametrize("stop", ["deadline", "cancel"])
async def test_queued_statement_stops_without_running(server, monkeypatch, busy_pool, stop):
    """Waiting for a worker counts against the deadline; a CancelRequest
    withdraws waiting work. Either way the statement never runs, and
    statements stopped one after another while the worker stays busy hand
    the pool no more statements than it has workers. Once the worker is
    free, the next statement runs."""
    ran = []
    execute = server._catalogue.execute
    monkeypatch.setattr(
        server._catalogue, "execute", lambda *a, **k: ran.append(a) or execute(*a, **k))
    monkeypatch.setattr(
        jdbc_server, "system_snapshot_get", lambda _key: 0.3 if stop == "deadline" else 60)
    key = (server._pid, server._cancel_secret)
    reason = _TIMEOUT if stop == "deadline" else _CANCELLED
    for _ in range(3):
        started = time.monotonic()
        running = asyncio.create_task(
            server._execute_for_extended("SELECT nspname FROM pg_namespace"))
        if stop == "cancel":
            for _ in range(500):
                if key in jdbc_server._inflight_tasks:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)  # let it reach the worker queue
            jdbc_server._inflight_tasks[key].cancel()  # what a CancelRequest does
        _cols, _rows, err = await asyncio.wait_for(running, 5)
        assert err == (f"Catalogue query failed: {reason}", "57014")
        assert time.monotonic() - started < 5
    assert jdbc_server._CATALOGUE_EXECUTOR.handed == 1
    busy_pool()  # the worker is free again: nothing was left queued to run
    assert ran == []
    monkeypatch.setattr(jdbc_server, "system_snapshot_get", lambda _key: 10)
    _cols, rows, err = await server._execute_for_extended(
        "SELECT nspname FROM pg_namespace WHERE nspname = 'pg_catalog'")
    assert err is None and rows == [["pg_catalog"]]
    assert ran and jdbc_server._CATALOGUE_EXECUTOR.handed == 2


async def test_byte_ceiling_refuses_on_every_protocol_path(server, monkeypatch):
    """A catalogue result with few short rows that together pass the query
    byte ceiling fails 54000 with no DataRow, on the simple, extended and
    batch paths; a smaller statement still runs."""
    monkeypatch.setattr(jdbc_server.router_client, "_query_byte_ceiling", lambda: 40)
    wide = "SELECT typname FROM pg_type LIMIT 5"
    narrow = "SELECT typname FROM pg_type WHERE typname = 'int4'"

    _cols, _rows, err = await server._execute_for_extended(wide)
    assert err[1] == "54000"

    for run in (
        lambda w: server._handle_query(wide, w),
        lambda w: server._handle_catalogue_batch([narrow, wide], w),
    ):
        writer = _FakeWriter()
        await run(writer)
        frames = _backend_frames(writer.payload)
        error = next(body for kind, body in frames if kind == "E")
        assert b"C54000\x00" in error
        assert [body for kind, body in frames if kind == "D"] in (
            [], [proto.data_row(["int4"])[5:]])

    _cols, rows, err = await server._execute_for_extended(narrow)
    assert err is None and rows == [["int4"]]

    # Within the limits, rows are drained as they are written: at most two
    # DataRows, and never two statements' answers, queued between waits.
    monkeypatch.setattr(jdbc_server, "_WRITE_DRAIN_ROWS", 2)
    monkeypatch.setattr(jdbc_server.router_client, "_query_byte_ceiling", lambda: 0)
    queued = [[]]

    class _Draining(_FakeWriter):
        def write(self, payload):
            super().write(payload)
            queued[-1].append(chr(payload[0]))

        async def drain(self):
            queued.append([])

    writer = _Draining()
    await server._handle_catalogue_batch([narrow, wide], writer)
    assert [kind for kind, _ in _backend_frames(writer.payload)].count("D") == 6
    assert max(batch.count("D") for batch in queued) == 2
    assert max(batch.count("C") for batch in queued) == 1


@pytest.mark.parametrize(("statement", "sqlstate"), [
    ("SELECT * FROM pg_nonexistent_relation", "42P01"),
    ("SELECT * FROM information_schema.nonexistent_relation", "42P01"),
    ("SELECT nonexistent_function(oid) FROM pg_class", "42883"),
    ("SELECT nonexistent_column FROM pg_class", "42703"),
])
def test_catalogue_reports_postgres_object_errors(statement, sqlstate):
    catalogue = CatalogueDB(model_names=[], table_columns={})
    try:
        for run in (catalogue.execute, catalogue.describe):
            with pytest.raises(CatalogueQueryError) as error:
                run(statement)
            assert error.value.sqlstate == sqlstate
    finally:
        catalogue.close()
