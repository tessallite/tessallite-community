"""Bug-10543 - a parameterised catalogue statement loads only the relation it names.

Owner DBeaver session 2026-09-30 19:21: DBeaver's dependency query
(``... FROM pg_catalog.pg_depend dep ... WHERE dep.refobjid = $1``) made the
gateway build the governed field surface of EVERY relation (13 of 13, ~30 s),
and DBeaver gave up. Two causes:

* at Describe the ``$1`` is still unbound, so the OID filter could not be
  resolved and the statement was treated as an unfiltered column listing;
* ``objid`` / ``refobjid`` (pg_depend) were not recognised as relation-OID
  filters even once bound.

A catalogue statement's result shape comes from the catalogue layout, so
Describe loads nothing; Execute loads only the relation the bound OID names.

Driven through PGWireServer._run with raw extended-protocol messages the way
pgjdbc sends them (Parse with an int4 parameter type, Describe statement,
Bind with the value in text format, Execute); the metadata fetch is faked as
in the Bug-10535 tests. Test escape: the lazy-load tests used literal-valued
statements only. Guard: this file. Tier: T2.
"""
from __future__ import annotations

import asyncio
import struct
from unittest.mock import AsyncMock

import pytest

from test_bug10535_lazy_jdbc_catalogue import (
    _RELATIONS,
    _clear_caches,  # noqa: F401  (autouse fixture: fresh metadata caches)
    _no_column_warmup,  # noqa: F401  (autouse fixture: statement-path laziness)
    _connect,
    _Writer,
    _deferred,
    _listing,
    _msg,
    _server,
)

_INT4 = 23
# Relation OIDs follow the listing order from 16384 (the catalogue's base).
_MODELY_BUSINESS_OID = 16384 + _RELATIONS.index("modely_business")


def _prepared(sql: str, value: str) -> bytes:
    """Parse/Describe/Sync then Bind/Execute/Sync with one text-format int4 param."""
    param = value.encode()
    return (
        _msg("P", b"\x00" + sql.encode() + b"\x00" + struct.pack("!HI", 1, _INT4))
        + _msg("D", b"S\x00")
        + _msg("S", b"")
        + _msg(
            "B",
            b"\x00\x00"
            + struct.pack("!HH", 1, 0)            # one param format: text
            + struct.pack("!H", 1)                # one param value
            + struct.pack("!i", len(param)) + param
            + struct.pack("!H", 0),               # result formats: default
        )
        + _msg("E", b"\x00" + struct.pack("!I", 0))
        + _msg("S", b"")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("statement", [
    # DBeaver's dependency lookup shape (joins the table's columns).
    "SELECT dep.deptype, dep.objid, attr.attname FROM pg_catalog.pg_depend dep "
    "LEFT JOIN pg_catalog.pg_attribute attr ON attr.attrelid = dep.refobjid "
    "AND attr.attnum = dep.refobjsubid WHERE dep.refobjid = $1",
    # DBeaver's column lookup shape (TableCache columns).
    "SELECT c.relname, a.attname FROM pg_catalog.pg_attribute a "
    "JOIN pg_catalog.pg_class c ON a.attrelid = c.oid "
    "WHERE NOT a.attisdropped AND c.oid = $1",
])
async def test_bound_oid_loads_only_the_named_relation(statement):
    deferred = _deferred()
    fetch = AsyncMock(return_value=_listing(deferred))
    reader = asyncio.StreamReader()
    reader.feed_data(_prepared(statement, str(_MODELY_BUSINESS_OID)))
    reader.feed_data(b"X" + struct.pack("!I", 4))

    writer = await _connect(_server(), reader, fetch)

    # No ErrorResponse: the statement was answered.
    assert b"catalogue query failed" not in writer.buf.lower()
    assert {name: col.loads for name, col in deferred.items()} == {
        "modely": 0, "modely_business": 1, "modely_technical": 0,
    }


_NONE = {"modely": 0, "modely_business": 0, "modely_technical": 0}
_ONE = {"modely": 0, "modely_business": 1, "modely_technical": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("statement, expected", [
    # DBeaver "References": constraints pointing at the table.
    ("SELECT DISTINCT connamespace FROM pg_catalog.pg_constraint WHERE confrelid = $1", _ONE),
    # DBeaver "Triggers", "Rules", "Policies": rows that never depend on columns.
    ("SELECT x.oid, x.* FROM pg_catalog.pg_trigger x WHERE x.tgrelid = $1", _NONE),
    ("SELECT r.oid, r.* FROM pg_rewrite r WHERE r.ev_class = $1", _NONE),
    ("SELECT * FROM pg_catalog.pg_policy p WHERE p.polrelid = $1", _NONE),
    # Dependency rows alone never depend on columns.
    ("SELECT dep.deptype, dep.objid FROM pg_catalog.pg_depend dep WHERE dep.refobjid = $1", _NONE),
])
async def test_dbeaver_table_views_load_at_most_the_named_relation(statement, expected):
    """Owner DBeaver re-test 2026-09-30 19:33: References, Triggers and Rules
    each loaded all 13 relations (~64 s) because confrelid / tgrelid /
    ev_class were not relation-OID filters and pg_trigger / pg_rewrite were
    treated as column listings."""
    deferred = _deferred()
    fetch = AsyncMock(return_value=_listing(deferred))
    reader = asyncio.StreamReader()
    reader.feed_data(_prepared(statement, str(_MODELY_BUSINESS_OID)))
    reader.feed_data(b"X" + struct.pack("!I", 4))

    writer = await _connect(_server(), reader, fetch)

    assert b"catalogue query failed" not in writer.buf.lower()
    assert {name: col.loads for name, col in deferred.items()} == expected


@pytest.mark.asyncio
async def test_background_warmup_builds_every_relation_without_blocking(monkeypatch):
    """Owner decision 2026-09-30 (option A): after the relation list loads,
    every deferred relation's columns build in the background, so a later
    schema-wide request (DBeaver's Indexes view) is served from the cache.
    The statement that triggered the listing is answered first, and no
    relation is built twice."""
    monkeypatch.setenv("GATEWAY_JDBC_COLUMN_WARMUP", "true")
    deferred = _deferred({name: 0.2 for name in _RELATIONS})
    fetch = AsyncMock(return_value=_listing(deferred))
    server = _server()
    reader = asyncio.StreamReader()
    # A table listing (names only), then the client stays connected briefly.
    reader.feed_data(
        _msg("Q", b"SELECT relname FROM pg_catalog.pg_class\x00")
    )

    async def _finish_later():
        await asyncio.sleep(0.6)
        reader.feed_data(b"X" + struct.pack("!I", 4))

    finisher = asyncio.ensure_future(_finish_later())
    writer = await _connect(server, reader, fetch)
    await finisher

    assert b"modely" in writer.buf  # the listing was answered
    assert {name: col.loads for name, col in deferred.items()} == {
        "modely": 1, "modely_business": 1, "modely_technical": 1,
    }


@pytest.mark.asyncio
async def test_warmup_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("GATEWAY_JDBC_COLUMN_WARMUP", "false")
    deferred = _deferred()
    fetch = AsyncMock(return_value=_listing(deferred))
    reader = asyncio.StreamReader()
    reader.feed_data(_msg("Q", b"SELECT relname FROM pg_catalog.pg_class\x00"))
    reader.feed_data(b"X" + struct.pack("!I", 4))
    await _connect(_server(), reader, fetch)
    assert {name: col.loads for name, col in deferred.items()} == _NONE


@pytest.mark.asyncio
async def test_requested_columns_finish_while_other_relations_warm(monkeypatch):
    """Bug-11106: whole-workspace prefetch must not exhaust a demand's deadline.

    Use real shared deferred builds and the catalogue statement path. Only the
    expensive governed builder is isolated, with one worker as on a busy Core.
    The requested relation is behind unrelated relations in the warm-up order.
    """
    from src import router_client
    from src.jdbc import server as server_module

    monkeypatch.setenv("GATEWAY_JDBC_COLUMN_WARMUP", "true")
    monkeypatch.setenv("GATEWAY_JDBC_METADATA_TIMEOUT_SECONDS", "0.05")
    fixture = _deferred()
    worker = asyncio.Semaphore(1)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    completed = []

    async def build(name):
        async with worker:
            if name == "modely_business":
                first_started.set()
                await release_first.wait()
            elif name == "modely_technical":
                await asyncio.sleep(0.12)
            completed.append(name)
            return fixture[name].columns

    deferred = {
        name: router_client.DeferredRelationColumns(name, lambda n=name: build(n))
        for name in ("modely_business", "modely_technical", "modely")
    }
    monkeypatch.setattr(
        server_module, "fetch_model_metadata", AsyncMock(return_value=_listing(deferred)),
    )
    server = _server()
    server._lazy_catalogue = True
    writer = _Writer()
    sql = (
        "SELECT column_name, ordinal_position, is_nullable, data_type "
        "FROM information_schema.columns "
        "WHERE table_schema = 'project1' AND table_name = 'modely' "
        "ORDER BY ordinal_position"
    )
    await server._load_metadata(writer)
    await asyncio.wait_for(first_started.wait(), 1)
    demand = asyncio.ensure_future(server._ensure_metadata(sql, writer))
    await asyncio.sleep(0)
    release_first.set()
    try:
        await demand
        _, rows = server._catalogue.execute(sql)
        assert [row[0] for row in rows] == ["region", "revenue"]
    finally:
        await server._column_warmup
        await asyncio.gather(*(loader.load() for loader in deferred.values()))
        server._catalogue.close()
    assert sorted(completed) == sorted(_RELATIONS), "all relations must still warm once"


@pytest.mark.asyncio
async def test_slow_prefetch_does_not_accumulate_unfinished_builds(monkeypatch):
    """Bug-11106: a caller timeout cannot release capacity for a shielded build.

    A short statement deadline must not make background warming start more
    governed builds while its earlier shared build is still running.
    """
    from src import router_client

    monkeypatch.setenv("GATEWAY_JDBC_COLUMN_WARMUP", "true")
    monkeypatch.setenv("GATEWAY_JDBC_METADATA_TIMEOUT_SECONDS", "0.02")
    release = asyncio.Event()
    started = asyncio.Event()
    builds = []

    async def build(name):
        builds.append(name)
        started.set()
        await release.wait()
        return _deferred()[name].columns

    server = _server()
    server._deferred_columns = {
        name: router_client.DeferredRelationColumns(name, lambda n=name: build(n))
        for name in _RELATIONS
    }
    server._start_column_warmup()
    await asyncio.wait_for(started.wait(), 1)
    await asyncio.sleep(0.08)
    running_before_release = list(builds)
    release.set()
    await server._column_warmup
    await asyncio.gather(*(loader.load() for loader in server._deferred_columns.values()))
    assert running_before_release == ["modely"], "unfinished shared builds exceeded prefetch capacity"
    assert builds == _RELATIONS, "every relation must still warm exactly once"


_NPGSQL_COMPOSITE_FIELDS = (
    "/*** Load field definitions for (free-standing) composite types ***/\n"
    "SELECT typ.oid, att.attname, att.atttypid\n"
    "FROM pg_type AS typ\n"
    "JOIN pg_namespace AS ns ON (ns.oid = typ.typnamespace)\n"
    "JOIN pg_class AS cls ON (cls.oid = typ.typrelid)\n"
    "JOIN pg_attribute AS att ON (att.attrelid = typ.typrelid)\n"
    "WHERE\n"
    "  (typ.typtype = 'c' AND cls.relkind='c') AND\n"
    "  attnum > 0 AND     /* Don't load system attributes */\n"
    "  NOT attisdropped\n"
    "ORDER BY typ.oid, att.attnum"
)


@pytest.mark.asyncio
async def test_power_bi_character_set_probe_builds_no_relation():
    """Power BI start-up, owner test 2026-10-01 23:23: this probe waited ~44 s
    while every field surface was built, and two slow models timed out."""
    deferred = _deferred()
    fetch = AsyncMock(return_value=_listing(deferred))
    reader = asyncio.StreamReader()
    reader.feed_data(_prepared(
        "select character_set_name from INFORMATION_SCHEMA.character_sets "
        "where 1 = $1", "1",
    ))
    reader.feed_data(b"X" + struct.pack("!I", 4))

    writer = await _connect(_server(), reader, fetch)

    assert b"catalogue query failed" not in writer.buf.lower()
    assert {name: col.loads for name, col in deferred.items()} == _NONE


@pytest.mark.asyncio
async def test_npgsql_composite_type_loading_builds_no_relation():
    """Power BI (Npgsql 4.0.17) start-up, owner test 2026-09-30 21:46: this
    statement asks only for composite types (relkind 'c'), never a model
    relation, but it built all 14 field surfaces (~27 s); Power BI then gave
    up and reported the table as not supported in DirectQuery."""
    deferred = _deferred()
    fetch = AsyncMock(return_value=_listing(deferred))
    reader = asyncio.StreamReader()
    reader.feed_data(_msg("Q", _NPGSQL_COMPOSITE_FIELDS.encode() + b"\x00"))
    reader.feed_data(b"X" + struct.pack("!I", 4))

    writer = await _connect(_server(), reader, fetch)

    assert b"catalogue query failed" not in writer.buf.lower()
    assert {name: col.loads for name, col in deferred.items()} == _NONE
