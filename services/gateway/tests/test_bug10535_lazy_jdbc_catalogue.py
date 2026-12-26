"""Bug-10535 — a workspace JDBC connection is usable immediately; its catalogue
loads lazily, per model-persona relation.

The owner connected Jaspersoft Studio (pgjdbc 42.x) with database 'acme-demo'
(the whole workspace). The gateway sent ReadyForQuery, then built every model's
governed field surface before reading the driver's first statement: 48 s (88 s
for a concurrent session), so the BI tool gave up after ``SET application_name``.
Its table listing then failed anyway: pgjdbc's getSchemas / getTables filter
with PostgreSQL regex operators (``nspname !~ '^pg_temp_'``) the SQLite
catalogue could not parse.

Owner contract: "the attribute list is served per request on the combination"
(one JDBC relation = one model-persona combination):
  * connect and driver start-up statements do no metadata work;
  * a schema/table listing lists the relations the caller may use without
    building any field surface;
  * a column listing or query for one relation builds only that relation's
    field surface; an unfiltered column listing builds all of them
    concurrently, refusing a partial answer if any required relation is slow;
  * one slow model's listing fetch does not block the other models.

Execution scope: isolated. Gate tier: T2.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import struct
import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from src import router_client
from src.jdbc.catalogue import CatalogueDB
from src.jdbc.server import PGWireServer
from src.router_client import ModelMetadataUnavailable

MODEL_ID = "11111111-1111-1111-1111-111111111111"
PERSONA_ID = "22222222-2222-2222-2222-222222222222"

# pgjdbc 42.5.1 DatabaseMetaData texts (PgDatabaseMetaData.class), as sent by
# Jaspersoft Studio: getSchemas(), getTables(null, null, "%", {TABLE, VIEW}),
# getColumns(null, <schema>, <table>, "%") and getPrimaryKeys(null, <schema>,
# <table>).
PGJDBC_GET_SCHEMAS = (
    "SELECT nspname AS TABLE_SCHEM, NULL AS TABLE_CATALOG FROM pg_catalog.pg_namespace "
    " WHERE nspname <> 'pg_toast' AND (nspname !~ '^pg_temp_'  OR nspname = "
    "(pg_catalog.current_schemas(true))[1]) AND (nspname !~ '^pg_toast_temp_'  OR "
    "nspname = replace((pg_catalog.current_schemas(true))[1], 'pg_temp_', "
    "'pg_toast_temp_'))  ORDER BY TABLE_SCHEM"
)
_PGJDBC_GET_TABLES_SELECT = (
    "SELECT NULL AS TABLE_CAT, n.nspname AS TABLE_SCHEM, c.relname AS TABLE_NAME,  "
    "CASE n.nspname ~ '^pg_' OR n.nspname = 'information_schema'  WHEN true THEN "
    "CASE  WHEN n.nspname = 'pg_catalog' OR n.nspname = 'information_schema' THEN "
    "CASE c.relkind   WHEN 'r' THEN 'SYSTEM TABLE'   WHEN 'v' THEN 'SYSTEM VIEW'   "
    "WHEN 'i' THEN 'SYSTEM INDEX'   ELSE NULL   END  WHEN n.nspname = 'pg_toast' THEN "
    "CASE c.relkind   WHEN 'r' THEN 'SYSTEM TOAST TABLE'   WHEN 'i' THEN "
    "'SYSTEM TOAST INDEX'   ELSE NULL   END  ELSE CASE c.relkind   WHEN 'r' THEN "
    "'TEMPORARY TABLE'   WHEN 'p' THEN 'TEMPORARY TABLE'   WHEN 'i' THEN "
    "'TEMPORARY INDEX'   WHEN 'S' THEN 'TEMPORARY SEQUENCE'   WHEN 'v' THEN "
    "'TEMPORARY VIEW'   ELSE NULL   END  END  WHEN false THEN CASE c.relkind  "
    "WHEN 'r' THEN 'TABLE'  WHEN 'p' THEN 'PARTITIONED TABLE'  WHEN 'i' THEN 'INDEX'  "
    "WHEN 'P' then 'PARTITIONED INDEX'  WHEN 'S' THEN 'SEQUENCE'  WHEN 'v' THEN 'VIEW'  "
    "WHEN 'c' THEN 'TYPE'  WHEN 'f' THEN 'FOREIGN TABLE'  WHEN 'm' THEN "
    "'MATERIALIZED VIEW'  ELSE NULL  END  ELSE NULL  END  AS TABLE_TYPE, "
    "d.description AS REMARKS,  '' as TYPE_CAT, '' as TYPE_SCHEM, '' as TYPE_NAME, "
    "'' AS SELF_REFERENCING_COL_NAME, '' AS REF_GENERATION  FROM "
    "pg_catalog.pg_namespace n, pg_catalog.pg_class c  LEFT JOIN "
    "pg_catalog.pg_description d ON (c.oid = d.objoid AND d.objsubid = 0  and "
    "d.classoid = 'pg_class'::regclass)  WHERE c.relnamespace = n.oid "
)
PGJDBC_GET_TABLES = (
    _PGJDBC_GET_TABLES_SELECT
    + " AND c.relname LIKE '%' AND (false  OR ( c.relkind = 'r' AND n.nspname !~ "
    "'^pg_' AND n.nspname <> 'information_schema' )  OR ( c.relkind = 'v' AND "
    "n.nspname <> 'pg_catalog' AND n.nspname <> 'information_schema' ) )  "
    "ORDER BY TABLE_TYPE,TABLE_SCHEM,TABLE_NAME "
)


def pgjdbc_get_columns(table_clause: str) -> str:
    return (
        "SELECT * FROM (SELECT n.nspname,c.relname,a.attname,a.atttypid,a.attnotnull "
        "OR (t.typtype = 'd' AND t.typnotnull) AS attnotnull,a.atttypmod,a.attlen,"
        "t.typtypmod,row_number() OVER (PARTITION BY a.attrelid ORDER BY a.attnum) "
        "AS attnum, nullif(a.attidentity, '') as attidentity,nullif(a.attgenerated, "
        "'') as attgenerated,pg_catalog.pg_get_expr(def.adbin, def.adrelid) AS adsrc,"
        "dsc.description,t.typbasetype,t.typtype  FROM pg_catalog.pg_namespace n  "
        "JOIN pg_catalog.pg_class c ON (c.relnamespace = n.oid)  JOIN "
        "pg_catalog.pg_attribute a ON (a.attrelid=c.oid)  JOIN pg_catalog.pg_type t "
        "ON (a.atttypid = t.oid)  LEFT JOIN pg_catalog.pg_attrdef def ON "
        "(a.attrelid=def.adrelid AND a.attnum = def.adnum)  LEFT JOIN "
        "pg_catalog.pg_description dsc ON (c.oid=dsc.objoid AND a.attnum = "
        "dsc.objsubid)  LEFT JOIN pg_catalog.pg_class dc ON (dc.oid=dsc.classoid AND "
        "dc.relname='pg_class')  LEFT JOIN pg_catalog.pg_namespace dn ON "
        "(dc.relnamespace=dn.oid AND dn.nspname='pg_catalog')  WHERE c.relkind in "
        "('r','p','v','f','m') and a.attnum > 0 AND NOT a.attisdropped "
        + table_clause
        + ") c WHERE true  AND attname LIKE '%' ORDER BY nspname,c.relname,attnum "
    )


def pgjdbc_get_primary_keys(schema: str, table: str) -> str:
    inner = (
        " SELECT NULL AS TABLE_CAT, n.nspname AS TABLE_SCHEM,   ct.relname AS "
        "TABLE_NAME, a.attname AS COLUMN_NAME,   "
        "(information_schema._pg_expandarray(i.indkey)).n AS KEY_SEQ, ci.relname AS "
        "PK_NAME,   information_schema._pg_expandarray(i.indkey) AS KEYS, a.attnum AS "
        "A_ATTNUM FROM pg_catalog.pg_class ct   JOIN pg_catalog.pg_attribute a ON "
        "(ct.oid = a.attrelid)   JOIN pg_catalog.pg_namespace n ON (ct.relnamespace = "
        "n.oid)   JOIN pg_catalog.pg_index i ON ( a.attrelid = i.indrelid)   JOIN "
        "pg_catalog.pg_class ci ON (ci.oid = i.indexrelid) WHERE true "
        f" AND n.nspname = '{schema}' AND ct.relname = '{table}' AND i.indisprimary "
    )
    return (
        "SELECT        result.TABLE_CAT,        result.TABLE_SCHEM,        "
        "result.TABLE_NAME,        result.COLUMN_NAME,        result.KEY_SEQ,        "
        "result.PK_NAME FROM      (" + inner + " ) result where  result.A_ATTNUM = "
        "(result.KEYS).x  ORDER BY result.table_name, result.pk_name, result.key_seq"
    )


@pytest.fixture(autouse=True)
def _no_column_warmup(monkeypatch):
    """These tests pin the statement path's laziness; the background warm-up
    (Bug-10543 option A) is covered in test_bug10543_parameterised_catalogue_loads."""
    monkeypatch.setenv("GATEWAY_JDBC_COLUMN_WARMUP", "false")


@pytest.fixture(autouse=True)
def _clear_caches():
    router_client._reset_metadata_caches_for_tests()
    yield
    router_client._reset_metadata_caches_for_tests()


# ---------------------------------------------------------------------------
# pgjdbc DatabaseMetaData texts against the catalogue emulation
# ---------------------------------------------------------------------------

_COLUMNS = [
    {"name": "region", "data_type": "text", "kind": "dimension", "is_primary_key": True},
    {"name": "revenue", "data_type": "numeric", "kind": "measure"},
]


def _catalogue() -> CatalogueDB:
    return CatalogueDB(
        model_names=["modely", "modely_business"],
        table_columns={"modely": _COLUMNS, "modely_business": _COLUMNS[:1]},
        table_model_id={"modely": MODEL_ID, "modely_business": MODEL_ID},
        tenant_slug="acme-demo",
        table_project_slug={"modely": "project1", "modely_business": "project1"},
    )


def test_pgjdbc_get_schemas_returns_the_project_schema():
    columns, rows = _catalogue().execute(PGJDBC_GET_SCHEMAS)
    # Bug-10539: PostgreSQL folds the unquoted aliases of this pgjdbc 42.5.1
    # text to lower case (pgjdbc resolves result names case-insensitively;
    # 42.7 quotes them, and those keep their upper case).
    assert [name for name, _oid in columns] == ["table_schem", "table_catalog"]
    assert ["project1", None] in rows


def test_pgjdbc_get_tables_returns_the_model_relations():
    _columns, rows = _catalogue().execute(PGJDBC_GET_TABLES)
    tables = {(row[1], row[2], row[3]) for row in rows}
    assert ("project1", "modely", "TABLE") in tables
    assert ("project1", "modely_business", "TABLE") in tables


def test_pgjdbc_get_columns_returns_the_relation_columns():
    _columns, rows = _catalogue().execute(pgjdbc_get_columns(
        " AND n.nspname LIKE 'project1' AND c.relname LIKE 'modely_business'"
    ))
    assert [(row[0], row[1], row[2]) for row in rows] == [
        ("project1", "modely_business", "region"),
    ]


def test_pgjdbc_get_primary_keys_returns_the_key_column():
    columns, rows = _catalogue().execute(pgjdbc_get_primary_keys("project1", "modely"))
    # Bug-10539: PostgreSQL's names for this text (unquoted, so folded).
    assert [name for name, _oid in columns][:4] == [
        "table_cat", "table_schem", "table_name", "column_name",
    ]
    assert rows == [[None, "project1", "modely", "region", "1", "modely_pkey"]]


def test_pgjdbc_42_get_primary_keys_with_key_count_returns_the_key_column():
    """Current pgjdbc (Jaspersoft Studio, 2026-09-30) also reads
    pg_index.indnkeyatts; the emulation had no such column and the call failed."""
    sql = pgjdbc_get_primary_keys("project1", "modely").replace(
        "a.attnum AS A_ATTNUM FROM", "a.attnum AS A_ATTNUM, i.indnkeyatts AS KEY_COUNT FROM",
    ).replace(
        "result.A_ATTNUM = (result.KEYS).x ",
        "result.A_ATTNUM = (result.KEYS).x  AND result.KEY_SEQ <= KEY_COUNT ",
    )
    assert "KEY_COUNT" in sql
    _columns, rows = _catalogue().execute(sql)
    assert rows == [[None, "project1", "modely", "region", "1", "modely_pkey"]]


def test_pgjdbc_get_max_index_keys_returns_a_value():
    _columns, rows = _catalogue().execute(
        "SELECT setting FROM pg_catalog.pg_settings WHERE name='max_index_keys'"
    )
    assert rows == [["32"]]


# ---------------------------------------------------------------------------
# Connection: lazy relation list, per-relation columns
# ---------------------------------------------------------------------------


class _CountingColumns:
    """Stands in for ``DeferredRelationColumns``: counts field-surface builds."""

    def __init__(self, relation: str, columns: list[dict], delay: float = 0.0):
        self.relation = relation
        self.columns = columns
        self.delay = delay
        self.loads = 0

    async def load(self) -> list[dict]:
        self.loads += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        return [dict(col) for col in self.columns]


_RELATIONS = ["modely", "modely_business", "modely_technical"]


def _deferred(delays: dict[str, float] | None = None) -> dict[str, _CountingColumns]:
    delays = delays or {}
    return {
        "modely": _CountingColumns("modely", _COLUMNS, delays.get("modely", 0.0)),
        "modely_business": _CountingColumns(
            "modely_business", _COLUMNS[:1], delays.get("modely_business", 0.0),
        ),
        "modely_technical": _CountingColumns(
            "modely_technical",
            [{"name": "sales__amount", "data_type": "numeric", "kind": "dimension"}],
            delays.get("modely_technical", 0.0),
        ),
    }


def _listing(deferred: dict[str, _CountingColumns]) -> tuple:
    return (
        list(_RELATIONS),
        {name: [] for name in _RELATIONS},
        {name: MODEL_ID for name in _RELATIONS},
        {},
        {},
        {"modely": None, "modely_business": PERSONA_ID, "modely_technical": None},
        {"modely": False, "modely_business": False, "modely_technical": True},
        {name: "modely" for name in _RELATIONS},
        {name: [] for name in _RELATIONS},
        {name: None for name in _RELATIONS},
        set(),
        {name: "project1" for name in _RELATIONS},
        deferred,
    )


class _Writer:
    def __init__(self) -> None:
        self.buf = bytearray()

    def write(self, data: bytes) -> None:
        self.buf.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None

    def get_extra_info(self, _name, default=None):
        return ("127.0.0.1", 55000)


def _query(sql: str) -> bytes:
    body = sql.encode("utf-8") + b"\x00"
    return b"Q" + struct.pack("!I", len(body) + 4) + body


def _reader(*statements: str) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    for sql in statements:
        reader.feed_data(_query(sql))
    reader.feed_data(b"X" + struct.pack("!I", 4))
    return reader


def _data_rows(buf: bytes) -> list[list[str | None]]:
    """Decode every DataRow ('D') in a backend byte stream."""
    rows: list[list[str | None]] = []
    pos = 0
    while pos + 5 <= len(buf):
        kind = chr(buf[pos])
        length = struct.unpack("!I", buf[pos + 1:pos + 5])[0]
        body = bytes(buf[pos + 5:pos + 1 + length])
        pos += 1 + length
        if kind != "D":
            continue
        count = struct.unpack("!H", body[:2])[0]
        offset = 2
        row: list[str | None] = []
        for _ in range(count):
            size = struct.unpack("!i", body[offset:offset + 4])[0]
            offset += 4
            if size < 0:
                row.append(None)
            else:
                row.append(body[offset:offset + size].decode("utf-8"))
                offset += size
        rows.append(row)
    return rows


def _server() -> PGWireServer:
    server = PGWireServer()
    server._tenant_slug = "acme-demo"
    server._jwt_token = "jwt"
    server._model_id = None
    server._tls_active = True
    return server


async def _connect(server: PGWireServer, reader, fetch) -> _Writer:
    writer = _Writer()
    with patch(
        "src.jdbc.server.proto.read_startup",
        new=AsyncMock(return_value={
            "type": "startup",
            "params": {"database": "acme-demo", "user": "admin@acme-demo.com"},
        }),
    ), patch.object(
        server, "_authenticate", new=AsyncMock(return_value=True),
    ), patch("src.jdbc.server.fetch_model_metadata", new=fetch):
        await server._run(reader, writer)
    return writer


@pytest.mark.asyncio
async def test_connect_and_driver_startup_statements_load_no_metadata():
    """ReadyForQuery and the driver's start-up statements never wait for the
    catalogue — the owner's session waited 48 s before ``SET application_name``."""
    fetch = AsyncMock(return_value=_listing(_deferred()))
    writer = await _connect(_server(), _reader(
        "SET application_name = 'PostgreSQL JDBC Driver'",
        "SET extra_float_digits = 3",
        "SHOW TRANSACTION ISOLATION LEVEL",
        "SELECT version()",
        "SELECT 1 LIMIT 1",
    ), fetch)

    fetch.assert_not_awaited()
    # AuthOK..ReadyForQuery, then one ReadyForQuery per statement.
    assert writer.buf.count(b"Z\x00\x00\x00\x05I") == 6
    # Bug-10539: version() reports the generated layout's PostgreSQL version.
    from src.jdbc.pg_catalogue_layout import reported_version_string
    assert reported_version_string().encode() in writer.buf


@pytest.mark.asyncio
async def test_table_listing_builds_no_field_surface():
    deferred = _deferred()
    fetch = AsyncMock(return_value=_listing(deferred))
    writer = await _connect(_server(), _reader(
        "SET application_name = 'PostgreSQL JDBC Driver'",
        PGJDBC_GET_SCHEMAS,
        PGJDBC_GET_TABLES,
    ), fetch)

    assert fetch.await_count == 2  # Each workspace listing validates live access.
    assert fetch.await_args.kwargs["defer_field_surfaces"] is True
    rows = _data_rows(writer.buf)
    assert ["project1", None] in rows
    listed = {row[2] for row in rows if len(row) > 3 and row[3] == "TABLE"}
    assert listed == set(_RELATIONS)
    assert {name: col.loads for name, col in deferred.items()} == {
        name: 0 for name in _RELATIONS
    }, "a table listing built a field surface"


@pytest.mark.asyncio
async def test_derived_relations_are_listed_only_when_a_statement_needs_them():
    """Bug-17594, Bug-19750: the first question of a session waited for every KPI
    list and for the plan of every Named Query."""
    fetch = AsyncMock(side_effect=lambda *a, **k: _listing(_deferred()))
    await _connect(_server(), _reader("SELECT region FROM modely"), fetch)
    assert [c.kwargs.get("defer_derived_relations", False) for c in fetch.await_args_list] == [True]

    for needs_all in (
        PGJDBC_GET_TABLES, 'SELECT * FROM "modely$KPIs"', 'SELECT * FROM "@top_regions"', "SELECT * FROM @top_regions",
    ):
        fetch.reset_mock()
        await _connect(_server(), _reader("SELECT region FROM modely", needs_all), fetch)
        deferred = [c.kwargs.get("defer_derived_relations", False) for c in fetch.await_args_list]
        assert deferred[0] is True and deferred[1] is False, needs_all


@pytest.mark.asyncio
async def test_column_listing_builds_only_the_requested_relation():
    deferred = _deferred()
    fetch = AsyncMock(return_value=_listing(deferred))
    get_columns = pgjdbc_get_columns(
        " AND n.nspname LIKE 'project1' AND c.relname LIKE 'modely_business'"
    )
    writer = await _connect(_server(), _reader(
        PGJDBC_GET_TABLES, get_columns, get_columns,
    ), fetch)

    assert {name: col.loads for name, col in deferred.items()} == {
        "modely": 0, "modely_business": 2, "modely_technical": 0,
    }
    column_rows = [row for row in _data_rows(writer.buf) if len(row) == 15]
    assert [(row[1], row[2]) for row in column_rows] == [
        ("modely_business", "region"),
        ("modely_business", "region"),
    ], "both workspace requests must return the authorised fields"


@pytest.mark.asyncio
async def test_loaded_array_columns_keep_sql_standard_catalogue_types():
    deferred = _deferred()
    deferred["modely_business"] = _CountingColumns("modely_business", [
        {"name": "tags", "data_type": "text[]"},
        {"name": "counts", "data_type": "integer[]"},
        {"name": "amounts", "data_type": "numeric[]"},
        {"name": "label", "data_type": "text"},
    ])
    fetch = AsyncMock(return_value=_listing(deferred))
    info_sql = (
        "SELECT column_name, data_type, udt_name FROM information_schema.columns "
        "WHERE table_schema = 'project1' AND table_name = 'modely_business' "
        "ORDER BY ordinal_position"
    )
    type_sql = (
        "SELECT a.attname, a.atttypid, t.typname, t.typelem "
        "FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid "
        "WHERE a.attrelid = 16385 AND a.attnum > 0 ORDER BY a.attnum"
    )
    writer = await _connect(_server(), _reader(info_sql, type_sql), fetch)
    assert deferred["modely_business"].loads == 2  # Each workspace request validates live access.
    assert _data_rows(writer.buf) == [
        ["tags", "ARRAY", "_text"],
        ["counts", "ARRAY", "_int4"],
        ["amounts", "ARRAY", "_numeric"],
        ["label", "text", "text"],
        ["tags", "1009", "_text", "25"],
        ["counts", "1007", "_int4", "23"],
        ["amounts", "1231", "_numeric", "1700"],
        ["label", "25", "text", "0"],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("view, expected", [
    ("model_freshness", [["modely", "revenue", None, None]]),
    ("model_lineage", [
        ["modely", "dimension", "region", None, None],
        ["modely", "measure", "revenue", None, None],
    ]),
])
async def test_trust_views_load_governed_columns_on_a_cold_connection(view, expected):
    """Bug-13100: freshness and lineage must not appear empty before a field-list read."""
    fetch = AsyncMock(return_value=_listing(_deferred()))
    writer = await _connect(_server(), _reader(
        f"SELECT * FROM info.{view} ORDER BY model_name, 2, 3",
    ), fetch)
    assert _data_rows(writer.buf) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("listing_sql", [
    pgjdbc_get_columns(""),
    "SELECT * FROM info.model_freshness",
    "SELECT * FROM info.model_lineage",
])
async def test_unfiltered_column_listing_refuses_a_partial_schema(monkeypatch, listing_sql):
    """Bug-11161: a timeout cannot turn a whole-schema listing into a partial
    success that changes when the client retries. A narrower available
    relation still works on the same connection after the refusal."""
    monkeypatch.setenv("GATEWAY_JDBC_METADATA_TIMEOUT_SECONDS", "0.3")
    deferred = _deferred({"modely": 30.0})
    fetch = AsyncMock(return_value=_listing(deferred))

    started = time.monotonic()
    get_business = pgjdbc_get_columns(
        " AND n.nspname LIKE 'project1' AND c.relname LIKE 'modely_business'"
    )
    writer = await _connect(
        _server(), _reader(listing_sql, get_business), fetch,
    )
    elapsed = time.monotonic() - started

    assert elapsed < 5, f"one slow relation blocked the listing for {elapsed:.1f}s"
    column_rows = [
        row for row in _data_rows(writer.buf)
        if len(row) == 15 and row[1].startswith("modely")
    ]
    assert b"C57014\x00" in writer.buf
    assert b"modely is not available yet" in writer.buf
    assert [(row[1], row[2]) for row in column_rows] == [
        ("modely_business", "region"),
    ], "the partial listing returned rows, or the next valid statement failed"
    assert writer.buf.count(b"Z\x00\x00\x00\x05I") == 3


@pytest.mark.asyncio
async def test_filtered_column_listing_of_a_slow_relation_is_refused(monkeypatch):
    """Bug-10583: a column listing that names a relation whose columns did not
    load is refused with a retryable error, never answered with an empty
    column set that the BI tool would cache as the table's schema."""
    monkeypatch.setenv("GATEWAY_JDBC_METADATA_TIMEOUT_SECONDS", "0.3")
    deferred = _deferred({"modely": 30.0})
    fetch = AsyncMock(return_value=_listing(deferred))
    get_columns = pgjdbc_get_columns(
        " AND n.nspname LIKE 'project1' AND c.relname LIKE 'modely'"
    )
    get_business = pgjdbc_get_columns(
        " AND n.nspname LIKE 'project1' AND c.relname LIKE 'modely_business'"
    )
    writer = await _connect(_server(), _reader(get_columns, get_business), fetch)

    assert b"C57014\x00" in writer.buf
    assert b"modely is not available yet" in writer.buf
    column_rows = [row for row in _data_rows(writer.buf) if len(row) == 15]
    assert [(row[1], row[2]) for row in column_rows] == [
        ("modely_business", "region"),
    ], "the refused listing returned rows, or the next statement did not run"
    # The connection stays usable: two statements, two ReadyForQuery after start-up.
    assert writer.buf.count(b"Z\x00\x00\x00\x05I") == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "sqlstate"), [(403, b"C42501\x00"), (503, b"C57014\x00")])
async def test_all_columns_of_a_refused_model_name_the_reason(monkeypatch, status, sqlstate):
    """Bug-19528: SELECT * on a model that needs a persona must not say "retry"."""
    response = httpx.Response(status, request=httpx.Request("GET", "http://router"), json={"detail": {
        "error_code": "PERSONA_ASSIGNMENT_REQUIRED", "message": "This model requires a persona.",
    }})
    monkeypatch.setattr(router_client, "get_model_field_surface", AsyncMock(
        side_effect=httpx.HTTPStatusError("refused", request=response.request, response=response)))
    deferred = _deferred()
    deferred["modely"] = router_client.DeferredRelationColumns("modely", functools.partial(
        router_client._governed_variant_columns, model={}, mid=MODEL_ID, jwt_token="jwt",
        table_name="modely", persona={}, include_hidden=False, deployed_version_id="v1",
        dimensions=[], measures=[], kpis=[], column_rows={}, uda_rows={},
    ))
    writer = await _connect(
        _server(), _reader("SELECT * FROM modely LIMIT 1"), AsyncMock(return_value=_listing(deferred)))
    assert sqlstate in writer.buf
    assert (b"This model requires a persona." in writer.buf) is (status == 403)


@pytest.mark.asyncio
async def test_simple_query_show_unknown_setting_errors_and_stays_usable():
    """Bug-10542 on the simple protocol: an ErrorResponse 42704, then
    ReadyForQuery, and the next statement still runs."""
    fetch = AsyncMock(return_value=_listing(_deferred()))
    writer = await _connect(_server(), _reader("SHOW no_such_setting", "SELECT 1"), fetch)
    assert b"C42704\x00" in writer.buf
    assert writer.buf.count(b"Z\x00\x00\x00\x05I") == 3
    assert ["1"] in _data_rows(writer.buf)


def test_model_query_needs_only_the_relations_it_reads():
    server = _server()
    server._lazy_catalogue = True
    listing = _listing(_deferred())
    server._table_model_id = listing[2]
    server._deferred_columns = dict(listing[12])
    server._catalogue = CatalogueDB(
        model_names=list(_RELATIONS), table_columns=listing[1],
    )

    assert server._relations_needing_columns(
        "SELECT region, SUM(revenue) FROM modely_business GROUP BY region"
    ) == {"modely_business"}
    assert server._relations_needing_columns("SELECT 1") == set()
    assert server._relations_needing_columns(
        "SELECT attname FROM pg_attribute WHERE attrelid = 16386"
    ) == {"modely_technical"}


@pytest.mark.parametrize("view", ["model_freshness", "model_lineage"])
def test_info_views_built_from_columns_load_the_relation_columns(view):
    """UAT batch 15: info.model_freshness has one row per measure, so reading it
    on a lazy catalogue must load the relations' columns, or it returns no rows."""
    server = _server()
    server._lazy_catalogue = True
    listing = _listing(_deferred())
    server._table_model_id = listing[2]
    server._deferred_columns = dict(listing[12])
    server._catalogue = CatalogueDB(
        model_names=list(_RELATIONS), table_columns=listing[1],
    )

    assert server._relations_needing_columns(f"SELECT * FROM info.{view}") == set(_RELATIONS)
    assert server._relations_needing_columns("SELECT * FROM info.model_owners") == set()


@pytest.mark.asyncio
async def test_a_failed_catalogue_listing_can_retry_on_the_same_connection():
    fetch = AsyncMock(side_effect=[
        ModelMetadataUnavailable("model-service down"), _listing(_deferred()),
    ])
    writer = await _connect(_server(), _reader(
        "SET application_name = 'x'", PGJDBC_GET_TABLES, PGJDBC_GET_TABLES, "SELECT 1",
    ), fetch)

    payload = bytes(writer.buf)
    assert b"57P03" in payload and b"FATAL" not in payload
    assert any("modely" in row for row in _data_rows(payload))
    assert fetch.await_count == 2


def _statement_rows(buf: bytes) -> list[list[list[str | None]]]:
    """The DataRows of each statement, split at its ReadyForQuery."""
    statements, start, pos = [], 0, 0
    while pos + 5 <= len(buf):
        end = pos + 1 + struct.unpack("!I", buf[pos + 1:pos + 5])[0]
        if chr(buf[pos]) == "Z":
            statements.append(_data_rows(bytes(buf[start:end])))
            start = end
        pos = end
    return statements[1:]  # the first ReadyForQuery ends the start-up


_IDENTIFIER_LIMIT_READS = (
    "SHOW max_identifier_length",
    "SELECT current_setting('max_identifier_length')",
    "SELECT setting FROM pg_catalog.pg_settings WHERE name = 'max_identifier_length'",
    "SELECT typlen - 1 FROM pg_catalog.pg_type WHERE typname = 'name'",
)
_PUBLISHED_NAMES = (
    "SELECT nspname FROM pg_catalog.pg_namespace",
    "SELECT relname FROM pg_catalog.pg_class",
    "SELECT typname FROM pg_catalog.pg_type",
    "SELECT attname FROM pg_catalog.pg_attribute",
    "SELECT conname FROM pg_catalog.pg_constraint",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("wide_bytes", [200, 1306], ids=["within-field-names", "past-field-names"])
async def test_identifier_limit_is_fixed_before_relation_columns_load(wide_bytes):
    """The identifier limit a client reads before any relation's columns load
    covers every name the catalogue publishes once they load: the longest
    permitted field name, primary-key index and foreign-key names. Loading the
    columns leaves SHOW, current_setting, pg_settings and the name type at that
    limit. Bug-14139, Bug-18028."""
    from shared.catalog_naming import FIELD_NAME_MAX_LENGTH, KPI_FIELD_PREFIX

    keyed = "k" * 57 + "é" * 3  # 63 bytes, so its key index name is 68
    wide = "w" * 64 + "__" + "é" * ((wide_bytes - 66) // 2)
    assert len(keyed.encode()) == 63 and len(wide.encode()) == wide_bytes
    longest_field = KPI_FIELD_PREFIX + "\U0001d538" * FIELD_NAME_MAX_LENGTH
    deferred = {
        keyed: _CountingColumns(keyed, [
            {"name": "region", "data_type": "text", "kind": "dimension", "is_primary_key": True},
            {"name": longest_field, "data_type": "float8", "kind": "measure"},
        ]),
        wide: _CountingColumns(wide, [
            {"name": "region", "data_type": "text", "kind": "dimension"},
            {"name": "amount", "data_type": "numeric", "kind": "measure"},
        ]),
    }
    relations = [keyed, wide]
    fetch = AsyncMock(return_value=(
        relations,
        {name: [] for name in relations},
        {name: MODEL_ID for name in relations},
        {},
        {},
        {name: None for name in relations},
        {name: False for name in relations},
        {name: "modely" for name in relations},
        {keyed: [], wide: [{
            "column_name": "region", "foreign_table_name": keyed, "foreign_column_name": "region",
        }]},
        {name: None for name in relations},
        set(),
        {name: "project1" for name in relations},
        deferred,
    ))
    writer = await _connect(_server(), _reader(
        *_IDENTIFIER_LIMIT_READS, pgjdbc_get_columns(""), *_PUBLISHED_NAMES,
        *_IDENTIFIER_LIMIT_READS,
    ), fetch)

    results = _statement_rows(writer.buf)
    reads = len(_IDENTIFIER_LIMIT_READS)
    before, after = results[:reads], results[-reads:]
    published = {
        row[0] for statement in results[reads + 1:-reads] for row in statement
    }
    assert {f"{keyed}_pkey", longest_field, f"{wide}_fkey_1"} <= published
    limit = before[0][0][0]
    assert before == after == [[[limit]]] * reads
    assert max(len(name.encode("utf-8")) for name in published) <= int(limit)


# ---------------------------------------------------------------------------
# router_client: deferred listing and concurrent per-model fetches
# ---------------------------------------------------------------------------


def _stub_models(monkeypatch, models: list[dict], *, slow: set[str] = frozenset()):
    surface_calls: list[tuple[str, str | None]] = []

    async def _list(tenant_slug, jwt_token):
        return models, ()

    async def _dims(mid, tenant, jwt, project_id="", persona_id=None):
        if mid in slow:
            await asyncio.sleep(30)
        return [{"id": f"{mid}-d1", "name": "region", "data_type": "text"}]

    async def _measures(mid, tenant, jwt, project_id="", persona_id=None):
        return [{"id": f"{mid}-m1", "name": "revenue", "default_agg": "sum"}]

    async def _personas(mid, tenant, jwt, project_id="", **kwargs):
        return [{"id": PERSONA_ID, "slug": "business", "name": "Business",
                 "applies_by_default": False, "automatic_selection_allowed": True}]

    async def _empty(*_args, **_kwargs):
        return []

    async def _model_kpis(mid, *_args, **_kwargs):
        if mid in slow:
            await asyncio.Future()
        return []

    async def _surface(mid, jwt, *, persona_id=None, **_kwargs):
        surface_calls.append((mid, persona_id))
        dimensions = await _dims(mid, "acme-demo", jwt)
        measures = [] if persona_id else await _measures(mid, "acme-demo", jwt)
        return {
            "dimensions": {row["id"] for row in dimensions},
            "measures": {row["id"] for row in measures},
            "hierarchies": set(),
            "jdbc_fields": {"dimensions": dimensions, "measures": measures},
        }

    monkeypatch.setattr(router_client, "_list_all_models_for_tenant_uncached", _list)
    monkeypatch.setattr(router_client, "get_model_dimensions", _dims)
    monkeypatch.setattr(router_client, "get_model_measures", _measures)
    monkeypatch.setattr(router_client, "get_model_personas", _personas)
    monkeypatch.setattr(router_client, "get_model_kpis", _model_kpis)
    monkeypatch.setattr(router_client, "get_deployed_named_queries", _empty)
    monkeypatch.setattr(router_client, "get_model_field_surface", _surface)
    return surface_calls


def _model(mid: str, slug: str) -> dict:
    return {
        "id": mid, "slug": slug, "project_id": "p1", "project_slug": "project1",
        "deployed_version_id": "v1",
    }


@pytest.mark.asyncio
@pytest.mark.no_field_surface_stub
async def test_deferred_listing_binds_no_field_surface_until_a_relation_is_loaded(
    monkeypatch,
):
    surface_calls = _stub_models(monkeypatch, [_model(MODEL_ID, "modely")])

    metadata = await router_client.fetch_model_metadata(
        None, "acme-demo", "jwt", defer_field_surfaces=True,
    )
    model_names, table_columns = metadata[0], metadata[1]
    deferred = metadata[12]

    assert {"modely", "modely_business"} <= set(model_names)
    assert surface_calls == [], "listing the relations bound a field surface"
    assert table_columns["modely_business"] == []

    columns = await deferred["modely_business"].load()
    assert surface_calls == [(MODEL_ID, PERSONA_ID)]
    assert [col["name"] for col in columns] == ["region"], (
        "the persona's relation must carry only the fields its bind keeps"
    )
    await deferred["modely_business"].load()
    assert len(surface_calls) == 1, "a loaded relation re-bound its surface"


@pytest.mark.asyncio
@pytest.mark.no_field_surface_stub
async def test_one_slow_model_refuses_the_workspace_listing(monkeypatch, caplog):
    monkeypatch.setenv("GATEWAY_JDBC_METADATA_TIMEOUT_SECONDS", "0.3")
    monkeypatch.setenv("GATEWAY_JDBC_METADATA_REQUEST_CONCURRENCY", "1")
    slow_id = "33333333-3333-3333-3333-333333333333"
    _stub_models(
        monkeypatch,
        [_model(slow_id, "modell"), _model(MODEL_ID, "modely")],
        slow={slow_id},
    )

    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger=router_client.logger.name):
        with pytest.raises(ModelMetadataUnavailable):
            await router_client.fetch_model_metadata(
                None, "acme-demo", "jwt", use_cache=True, defer_field_surfaces=True,
            )
    elapsed = time.monotonic() - started

    assert elapsed < 5, f"the slow model blocked the listing for {elapsed:.1f}s"
    assert any(slow_id in record.getMessage() for record in caplog.records)
    # A listing missing a model is degraded, so it is never cached.
    assert router_client._metadata_cache == {}


# ---------------------------------------------------------------------------
# Extended protocol: a statement Describe matches the rows Execute sends
# ---------------------------------------------------------------------------
# Found live after the lazy catalogue shipped: asyncpg prepares every statement
# (Parse + statement Describe), trusts that description, then Binds and
# Executes. A statement the gateway answers itself (SELECT 1, SELECT version(),
# SHOW) was described as NoData (0 columns) and then sent a 1-column DataRow:
# "the number of columns in the result row (1) is different from what was
# described (0)". pgjdbc pools validate with SELECT 1 over the same protocol.


def _msg(kind: str, body: bytes) -> bytes:
    return kind.encode() + struct.pack("!I", len(body) + 4) + body


def _extended(sql: str) -> bytes:
    return (
        _msg("P", b"\x00" + sql.encode() + b"\x00" + struct.pack("!H", 0))
        + _msg("D", b"S\x00")
        + _msg("S", b"")
        + _msg("B", b"\x00\x00" + struct.pack("!HHH", 0, 0, 0))
        + _msg("E", b"\x00" + struct.pack("!I", 0))
        + _msg("S", b"")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", [None, MODEL_ID])
@pytest.mark.parametrize("protocol", ["simple", "extended", "batch"])
async def test_column_rows_follow_current_policy_on_one_connection(monkeypatch, model_id, protocol):
    server = _server()
    server._model_id = model_id
    server._lazy_catalogue = True
    server._catalogue = _catalogue()
    policy = _COLUMNS

    async def revision(*args):
        return ((MODEL_ID, str(len(policy))) if model_id else None), None, None

    async def listing(*args, **kwargs):
        deferred = _deferred()
        deferred["modely"].columns = policy
        return _listing(deferred)

    monkeypatch.setattr(router_client, "current_metadata_revision", revision)
    monkeypatch.setattr(server, "_persona_cls_fingerprint", AsyncMock(return_value=None))
    monkeypatch.setattr("src.jdbc.server.fetch_model_metadata", listing)
    sql = "SELECT column_name FROM information_schema.columns WHERE table_name = 'modely' ORDER BY ordinal_position"
    if protocol == "extended":
        execute = _msg("E", bytes(5))
        request = _extended(sql).replace(execute, _msg("D", b"P\x00") + execute)
    elif protocol == "batch":
        request = _query(sql + "; " + sql.replace("'modely'", "'modely_business'"))
    else:
        request = _query(sql)

    async def columns():
        reader = asyncio.StreamReader()
        reader.feed_data(request + _msg("X", b""))
        writer = _Writer()
        await server._query_loop(reader, writer)
        assert "E" not in [kind for kind, _ in _frames(writer.buf)]
        return _data_rows(writer.buf)

    try:
        extra = [["region"]] if protocol == "batch" else []
        assert await columns() == [["region"], ["revenue"]] + extra
        policy = _COLUMNS[:1]
        assert await columns() == [["region"]] + extra
    finally:
        server._catalogue.close()


def _frames(buf: bytes) -> list[tuple[str, int | None]]:
    """(type, column count for RowDescription/DataRow) for each backend frame."""
    frames: list[tuple[str, int | None]] = []
    pos = 0
    while pos + 5 <= len(buf):
        kind = chr(buf[pos])
        length = struct.unpack("!I", buf[pos + 1:pos + 5])[0]
        body = bytes(buf[pos + 5:pos + 1 + length])
        pos += 1 + length
        count = struct.unpack("!H", body[:2])[0] if kind in "TD" else None
        frames.append((kind, count))
    return frames


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [
    "SELECT 1",
    "SELECT version()",
    "SELECT 1 LIMIT 1",
    "SHOW TRANSACTION ISOLATION LEVEL",
])
async def test_statement_describe_matches_the_executed_row(sql):
    fetch = AsyncMock(return_value=_listing(_deferred()))
    reader = asyncio.StreamReader()
    reader.feed_data(_extended(sql) + _msg("X", b""))
    writer = await _connect(_server(), reader, fetch)

    frames = _frames(bytes(writer.buf))
    start = [kind for kind, _ in frames].index("Z") + 1  # after start-up
    prepare_end = start + [kind for kind, _ in frames[start:]].index("Z")
    # The prepare round trip (Parse, statement Describe, Sync) is what asyncpg
    # records as the statement's columns.
    described = [count for kind, count in frames[start:prepare_end] if kind == "T"]
    rows = [count for kind, count in frames[prepare_end:] if kind == "D"]
    assert described == [1], (
        f"statement Describe of {sql!r} did not describe one column: "
        f"{frames[start:prepare_end]}"
    )
    assert rows == [1]
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_statement_describe_of_set_is_no_data_and_sends_no_row():
    fetch = AsyncMock(return_value=_listing(_deferred()))
    reader = asyncio.StreamReader()
    reader.feed_data(_extended("SET application_name = 'x'") + _msg("X", b""))
    writer = await _connect(_server(), reader, fetch)

    frames = _frames(bytes(writer.buf))
    start = [kind for kind, _ in frames].index("Z") + 1
    prepare_end = start + [kind for kind, _ in frames[start:]].index("Z")
    assert "n" in [kind for kind, _ in frames[start:prepare_end]], "SET must describe as NoData"
    kinds = [kind for kind, _ in frames[start:]]
    assert "T" not in kinds and "D" not in kinds
    assert "C" in kinds


@pytest.mark.asyncio
async def test_asyncpg_round_trip_over_the_extended_protocol():
    """A real asyncpg client: connect, SELECT 1, SELECT version(), SHOW."""
    asyncpg = pytest.importorskip("asyncpg")
    fetch = AsyncMock(return_value=_listing(_deferred()))

    async def _handle(reader, writer):
        server = PGWireServer()
        with patch.object(
            server, "_authenticate", new=AsyncMock(side_effect=_trust(server)),
        ), patch("src.jdbc.server.fetch_model_metadata", new=fetch):
            await server.handle_client(reader, writer)

    listener = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    try:
        conn = await asyncpg.connect(
            host="127.0.0.1", port=port, user="u", password="p",
            database="acme-demo", ssl=False, timeout=5,
        )
        try:
            assert await conn.fetchval("SELECT 1") == 1
            assert "Tessallite" in await conn.fetchval("SELECT version()")
            assert await conn.fetchval("SHOW TRANSACTION ISOLATION LEVEL") == "read committed"
            fetch.assert_not_awaited()
            # The reproduction's next steps: the table list, then one relation's
            # columns (built for that relation only).
            tables = await conn.fetch(
                "SELECT table_schema, table_name FROM information_schema.tables"
            )
            assert set(_RELATIONS) <= {row["table_name"] for row in tables}
            columns = await conn.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'modely'"
            )
            assert [row["column_name"] for row in columns] == ["region", "revenue"]
        finally:
            await conn.close()
    finally:
        listener.close()
        await listener.wait_closed()
    assert fetch.await_count == 4  # Describe and Execute for both workspace requests.
    loads = {name: col.loads for name, col in fetch.return_value[12].items()}
    assert loads == {"modely": 1, "modely_business": 0, "modely_technical": 0}


def _trust(server: PGWireServer):
    async def _authenticate(params, _reader, _writer):
        server._tenant_slug = "acme-demo"
        server._jwt_token = "jwt"
        server._model_id = None
        return True

    return _authenticate
