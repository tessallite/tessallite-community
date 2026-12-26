"""Bug-10618 / Bug-10614: a prepared statement's Describe matches its Execute.

asyncpg (and pgjdbc, Npgsql) Parse a statement, ask for its description
(Describe S), keep that description, then Bind and Execute. The gateway
described two kinds of statement as returning no columns (NoData) and then sent
rows, so asyncpg failed with "the number of columns in the result row (N) is
different from what was described (0)":

* Bug-10618: a model query naming a hidden field. Hidden fields are not in the
  relation's advertised columns (Bug-10602), but the router still runs a query
  that names one (owner decision). The executed result types such a column
  TEXT; Describe now reports the same column, typed the same way.
* Bug-10614: a FROM-less SELECT with a parameter (``SELECT $1``,
  ``SELECT 1 + $1``). Describe now reports the column, typed from the
  parameter's declared type or from the statement (``$1::int``, ``1 + $1``),
  and Execute serves the row in that shape whatever the bound value looks like.

Driven through raw extended-protocol messages, like the Bug-9235 and Bug-10543
guards. Execution scope: isolated. Gate tier: T1.
"""
from __future__ import annotations

from shared.semantic.kpi_rowset import evaluate_kpi_query

import struct

import pytest

from src.jdbc import protocol as proto
from src.jdbc.catalogue import CatalogueDB
from src.jdbc.server import PGWireServer
from src.router_client import QueryRouterError

_COLUMNS = [
    {"name": "region", "kind": "dimension", "data_type": "text"},
    {"name": "revenue", "kind": "measure", "data_type": "numeric"},
]


class _FakeWriter:
    def __init__(self) -> None:
        self.payload = b""

    def write(self, payload: bytes) -> None:
        self.payload += payload

    async def drain(self) -> None:
        pass


def _parse(sql: str, oids: list[int] | None = None) -> tuple[str, bytes]:
    oids = oids or []
    body = b"\x00" + sql.encode("utf-8") + b"\x00" + struct.pack("!H", len(oids))
    body += b"".join(struct.pack("!I", oid) for oid in oids)
    return "P", body


def _bind(values: list[bytes | None], binary_results: bool = True, *, binary_params: bool = True) -> tuple[str, bytes]:
    """Bind with one format code for every parameter and one for every result."""
    body = b"\x00\x00"
    body += struct.pack("!HH", 1, int(binary_params))
    body += struct.pack("!H", len(values))
    for v in values:
        body += struct.pack("!i", -1) if v is None else struct.pack("!i", len(v)) + v
    body += struct.pack("!HH", 1, 1) if binary_results else struct.pack("!H", 0)
    return "B", body


_DESCRIBE_S = ("D", b"S\x00")
_SYNC = ("S", b"")
_EXECUTE = ("E", b"\x00" + struct.pack("!I", 0))


def _frames(buf: bytes) -> list[tuple[str, bytes]]:
    frames = []
    pos = 0
    while pos + 5 <= len(buf):
        kind = chr(buf[pos])
        length = struct.unpack("!I", buf[pos + 1:pos + 5])[0]
        frames.append((kind, bytes(buf[pos + 5:pos + 1 + length])))
        pos += 1 + length
    return frames


def _row_description(body: bytes) -> list[tuple[str, int]]:
    count = struct.unpack("!H", body[:2])[0]
    pos, out = 2, []
    for _ in range(count):
        end = body.index(b"\x00", pos)
        name = body[pos:end].decode()
        pos = end + 1
        _table, _attnum, oid, _len, _mod, _fmt = struct.unpack("!IhIhih", body[pos:pos + 18])
        pos += 18
        out.append((name, oid))
    return out


def _parameter_descriptions(payload: bytes) -> list[list[int]]:
    descriptions = []
    for kind, body in _frames(payload):
        if kind == "t":
            count = struct.unpack("!H", body[:2])[0]
            descriptions.append(list(struct.unpack(f"!{count}I", body[2:])))
    return descriptions


def _data_row(body: bytes) -> list[bytes | None]:
    count = struct.unpack("!H", body[:2])[0]
    pos, out = 2, []
    for _ in range(count):
        length = struct.unpack("!i", body[pos:pos + 4])[0]
        pos += 4
        if length < 0:
            out.append(None)
            continue
        out.append(body[pos:pos + length])
        pos += length
    return out


def _described_and_rows(payload: bytes):
    """The prepare round trip's description (what asyncpg keeps) and the rows."""
    frames = _frames(payload)
    first_sync = [k for k, _ in frames].index("Z")
    prepare = frames[:first_sync]
    assert ("n", b"") not in prepare, f"statement described as NoData: {prepare}"
    described = [_row_description(b) for k, b in prepare if k == "T"]
    rows = [_data_row(b) for k, b in frames[first_sync:] if k == "D"]
    errors = [b for k, b in frames if k == "E"]
    return described, rows, errors


def _make_server(source_system: str | None = None, columns=None) -> PGWireServer:
    columns = columns if columns is not None else _COLUMNS
    table_columns = columns if isinstance(columns, dict) else {"modelx": columns}
    model_ids = {name: "model-1" for name in table_columns}
    server = PGWireServer()
    server._catalogue = CatalogueDB(
        model_names=list(table_columns),
        table_columns=table_columns,
        table_model_id=model_ids,
        tenant_slug="tenant",
        table_project_slug={name: "project1" for name in table_columns},
    )
    server._jwt_token = "token"
    server._tenant_slug = "tenant"
    server._client_kind = None
    server._looker_relations = set()
    server._tls_active = True
    server._session_vars = {}
    server._model_names = list(table_columns)
    server._table_model_id = model_ids
    server._table_project_slug = {name: "project1" for name in table_columns}
    server._table_include_hidden = {name: False for name in table_columns}
    server._table_persona_id = {name: None for name in table_columns}
    server._table_query_name = {}
    server._table_columns = table_columns
    server._table_trust_meta = (
        {"modelx": {"source_system": source_system}} if source_system else {}
    )
    return server


async def _run(frames, monkeypatch, router_result=None, source_system=None, columns=None, configure=None):
    import src.jdbc.server as jdbc_server

    calls: list[str] = []

    async def fake_execute_query(**kwargs):
        calls.append(kwargs["sql"])
        if isinstance(router_result, Exception):
            raise router_result
        if "$kpis" in kwargs["sql"].lower() and router_result is not None:
            columns, rows, error = evaluate_kpi_query(kwargs["sql"], router_result["columns"], router_result["rows"])
            assert error is None
            return {**router_result, "columns": columns, "rows": rows}
        return router_result

    monkeypatch.setattr(jdbc_server, "execute_query", fake_execute_query)
    seq = list(frames) + [("X", b"")]
    idx = [0]

    async def fake_read_message(_r):
        f = seq[idx[0]] if idx[0] < len(seq) else ("X", b"")
        idx[0] += 1
        return f

    monkeypatch.setattr(proto, "read_message", fake_read_message)
    writer = _FakeWriter()
    server = (
        _make_server(source_system) if columns is None
        else _make_server(source_system, columns)
    )
    # This fixture supplies a current governed list. Keep the real refresh
    # branch in Parse while giving it the matching persona/version witnesses.
    server._cls_project_id = "project-1"
    server._model_id = "model-1"
    server._catalogue_cls_fingerprint = "current"
    server._catalogue_metadata_revision = ("model-1", "v1")

    async def current_persona():
        return "current"

    async def current_revision(*_args, **_kwargs):
        return ("model-1", "v1"), None, None

    monkeypatch.setattr(server, "_persona_cls_fingerprint", current_persona)
    monkeypatch.setattr(jdbc_server.router_client, "current_metadata_revision", current_revision)
    if configure is not None:
        configure(server)
    await server._query_loop(None, writer)
    return writer.payload, calls


@pytest.mark.parametrize("source_system, value, binary_params, expected", [
    ("bigquery", b"\x00\xff'\\", True, b"\x00\xff'\\"),
    ("sqlserver", b"\x00\x00\x00\x00\x00\x00\x80\xff", True, b"\x00\x00\x00\x00\x00\x00\x80\xff"),
    ("bigquery", b"\\x00 FF 27 5c", False, b"\x00\xff'\\"),
    ("sqlserver", rb"\000\377'\\", False, b"\x00\xff'\\"),
    ("bigquery", b"", True, b""),
    ("sqlserver", None, True, None),
])
async def test_prepared_binary_filter_preserves_byte_values(monkeypatch, source_system, value, binary_params, expected):
    import sqlglot
    from sqlglot import exp

    sql = 'SELECT "payload" FROM "modelx" WHERE "payload" = $1'
    columns = [{"name": "payload", "kind": "dimension", "data_type": "bytea"}]
    messages = [_parse(sql, [proto.OID_BYTEA]), _DESCRIBE_S, _SYNC,
                _bind([value], binary_params=binary_params), _EXECUTE, _SYNC]
    rows = [] if expected is None else [{"payload": expected.hex()}]
    payload, calls = await _run(messages, monkeypatch, source_system=source_system, columns=columns,
                                router_result={"columns": ["payload"], "rows": rows})

    assert _parameter_descriptions(payload) == [[proto.OID_BYTEA]]
    described, result, errors = _described_and_rows(payload)
    assert errors == []
    assert described == [[("payload", proto.OID_BYTEA)]]
    assert result == ([] if expected is None else [[expected]])
    statement, = calls
    predicate = sqlglot.parse_one(statement, read="postgres").args["where"].this
    assert predicate.this.name == "payload"
    literal = predicate.expression
    if expected is None:
        assert isinstance(literal, exp.Cast) and isinstance(literal.this, exp.Null)
        assert literal.to.is_type("varbinary")
    else:
        assert isinstance(literal, exp.Decode)
        assert literal.args["charset"].this == "hex"
        assert bytes.fromhex(literal.this.this) == expected


@pytest.mark.parametrize("bind, sqlstate", [
    (_bind([b"\\x0z"], binary_params=False), b"22P02"),
    (("B", b"\x00\x00" + struct.pack("!HHHi", 1, 1, 1, 8) + b"\x00"), b"08P01"),
])
async def test_invalid_bytea_bind_is_refused_before_query_execution(monkeypatch, bind, sqlstate):
    sql = 'SELECT "payload" FROM "modelx" WHERE "payload" = $1'
    messages = [_parse(sql, [proto.OID_BYTEA]), bind, _EXECUTE, _SYNC]
    payload, calls = await _run(messages, monkeypatch)

    assert calls == []
    error, = [body for kind, body in _frames(payload) if kind == "E"]
    assert b"C" + sqlstate + b"\x00" in error


# ---------------------------------------------------------------------------
# Bug-10618: a hidden field named explicitly
# ---------------------------------------------------------------------------

async def test_hidden_dimension_is_described_as_executed(monkeypatch):
    """Bug-10618 / Bug-13392: count has PostgreSQL's bigint result type."""
    sql = "SELECT customer_id, count(*) AS n FROM modelx GROUP BY customer_id"
    payload, calls = await _run(
        [_parse(sql), _DESCRIBE_S, _SYNC, _bind([]), _EXECUTE, _SYNC],
        monkeypatch,
        router_result={"columns": ["customer_id", "n"],
                       "rows": [{"customer_id": "C1", "n": 3}]},
    )
    described, rows, errors = _described_and_rows(payload)
    assert errors == []
    assert described == [[("customer_id", proto.OID_TEXT), ("n", proto.OID_INT8)]]
    assert len(calls) == 1
    assert len(rows) == 1 and len(rows[0]) == 2
    assert rows[0][0] == b"C1"


async def test_hidden_measure_with_a_parameter_is_described_as_executed(monkeypatch):
    sql = "SELECT region, unique_customers FROM modelx WHERE region = $1 GROUP BY region"
    payload, calls = await _run(
        [_parse(sql), _DESCRIBE_S, _SYNC, _bind([b"EMEA"]), _EXECUTE, _SYNC],
        monkeypatch,
        router_result={"columns": ["region", "unique_customers"],
                       "rows": [{"region": "EMEA", "unique_customers": 99993}]},
    )
    described, rows, errors = _described_and_rows(payload)
    assert errors == []
    assert described == [[("region", proto.OID_TEXT), ("unique_customers", proto.OID_TEXT)]]
    assert "region = 'EMEA'" in calls[0]
    # Encoded as the TEXT it was described as, not a binary number.
    assert rows == [[b"EMEA", b"99993"]]


@pytest.mark.parametrize("sql", [
    "SELECT x.customer_id FROM (SELECT customer_id FROM modelx GROUP BY customer_id) x LIMIT 1",
    "WITH c AS (SELECT customer_id FROM modelx GROUP BY customer_id) SELECT customer_id FROM c LIMIT 1",
])
async def test_hidden_field_inside_a_subquery_or_cte_is_described_as_executed(sql, monkeypatch):
    """Bug-10634: the nested form of the hidden-field rule."""
    payload, calls = await _run(
        [_parse(sql), _DESCRIBE_S, _SYNC, _bind([]), _EXECUTE, _SYNC],
        monkeypatch,
        router_result={"columns": ["customer_id"], "rows": [{"customer_id": "C1"}]},
    )
    described, rows, errors = _described_and_rows(payload)
    assert errors == []
    assert described == [[("customer_id", proto.OID_TEXT)]]
    assert rows == [[b"C1"]]


async def test_star_over_a_subquery_naming_a_hidden_field(monkeypatch):
    payload, _calls = await _run(
        [_parse("SELECT * FROM (SELECT customer_id, region FROM modelx) x"), _DESCRIBE_S, _SYNC],
        monkeypatch,
    )
    described, _rows, _errors = _described_and_rows(payload)
    assert described == [[("customer_id", proto.OID_TEXT), ("region", proto.OID_TEXT)]]


@pytest.mark.parametrize("sql", [
    "SELECT * FROM (SELECT *, customer_id FROM modelx) x LIMIT 1",
    "WITH c AS (SELECT *, customer_id FROM modelx) SELECT * FROM c LIMIT 1",
    "SELECT x.* FROM (SELECT *, customer_id FROM modelx) x LIMIT 1",
])
async def test_nested_star_does_not_promote_explicit_hidden_columns(monkeypatch, sql):
    """MAIN-05 / Bug-10634: explicit hidden fields stay separate from stars.

    Exercise PostgreSQL Parse/Describe/Bind/Execute framing. The source has two
    advertised columns; Execute returns those plus one explicitly bound hidden
    field, so Describe must return that three-column shape exactly once.
    """
    payload, calls = await _run(
        [
            _parse(sql),
            _DESCRIBE_S,
            _SYNC,
            _bind([], binary_results=False),
            _EXECUTE,
            _SYNC,
        ],
        monkeypatch,
        router_result={
            "columns": ["region", "revenue", "customer_id"],
            "rows": [{"region": "EMEA", "revenue": "7.5", "customer_id": "C1"}],
        },
    )
    described, rows, errors = _described_and_rows(payload)

    assert errors == []
    assert described == [[
        ("region", proto.OID_TEXT),
        ("revenue", proto.OID_NUMERIC),
        ("customer_id", proto.OID_TEXT),
    ]]
    assert len(calls) == 1
    assert rows == [[b"EMEA", b"7.5", b"C1"]]


async def test_nested_join_stars_keep_each_source_scope_and_hidden_field(monkeypatch):
    """Bug-10634 / Bug-13392: joins retain PostgreSQL labels and each value."""
    sql = (
        "SELECT * FROM (SELECT a.*, b.*, a.customer_id "
        "FROM modelx a JOIN modelx b ON a.region = b.region) x"
    )
    payload, calls = await _run(
        [
            _parse(sql), _DESCRIBE_S, _SYNC,
            _bind([], binary_results=False), _EXECUTE, _SYNC,
        ],
        monkeypatch,
        router_result={
            "columns": ["region", "revenue", "region_1", "revenue_1", "customer_id"],
            "rows": [{
                "region": "EMEA", "revenue": "7.5", "region_1": "APAC",
                "revenue_1": "3.2", "customer_id": "C1",
            }],
        },
        source_system="postgresql",
    )
    described, rows, errors = _described_and_rows(payload)

    assert errors == []
    assert described == [[
        ("region", proto.OID_TEXT),
        ("revenue", proto.OID_NUMERIC),
        ("region", proto.OID_TEXT),
        ("revenue", proto.OID_NUMERIC),
        ("customer_id", proto.OID_TEXT),
    ]]
    assert calls == [sql]
    assert rows == [[b"EMEA", b"7.5", b"APAC", b"3.2", b"C1"]]


async def test_nested_duplicate_projection_names_follow_non_pg_executor_metadata(monkeypatch):
    sql = "SELECT * FROM (SELECT region, region FROM modelx) x"
    payload, _calls = await _run(
        [_parse(sql), _DESCRIBE_S, _SYNC],
        monkeypatch,
        source_system="bigquery",
    )
    described, _rows, errors = _described_and_rows(payload)
    assert errors == []
    assert described == [[
        ("region", proto.OID_TEXT),
        ("region", proto.OID_TEXT),
    ]]


async def test_filtered_totals_keep_duplicate_describe_labels_and_each_value(monkeypatch):
    sql = (
        "SELECT SUM(revenue) AS amount, AVG(revenue) AS amount, MIN(revenue) AS amount_1 "
        "FROM modelx WHERE region = 'EMEA'"
    )
    payload, calls = await _run(
        [_parse(sql), _DESCRIBE_S, _SYNC, _bind([], binary_results=False), _EXECUTE, _SYNC],
        monkeypatch,
        router_result={
            "columns": ["amount", "amount_2", "amount_1"],
            "rows": [{"amount": "12.0", "amount_2": "6.0", "amount_1": "4.0"}],
        },
    )
    described, rows, errors = _described_and_rows(payload)
    assert errors == []
    assert described == [[("amount", proto.OID_NUMERIC), ("amount", proto.OID_NUMERIC),
                          ("amount_1", proto.OID_NUMERIC)]]
    assert calls == [sql]
    assert rows == [[b"12.0", b"6.0", b"4.0"]]


async def test_star_over_the_relation_inside_a_subquery_lists_only_advertised_columns(monkeypatch):
    payload, _calls = await _run(
        [_parse("SELECT * FROM (SELECT * FROM modelx) x"), _DESCRIBE_S, _SYNC],
        monkeypatch,
    )
    described, _rows, _errors = _described_and_rows(payload)
    assert described == [[("region", proto.OID_TEXT), ("revenue", proto.OID_NUMERIC)]]


async def test_star_still_lists_only_advertised_columns(monkeypatch):
    payload, _calls = await _run(
        [_parse("SELECT * FROM modelx"), _DESCRIBE_S, _SYNC],
        monkeypatch,
    )
    described, _rows, _errors = _described_and_rows(payload)
    assert described == [[("region", proto.OID_TEXT), ("revenue", proto.OID_NUMERIC)]]


# ---------------------------------------------------------------------------
# Bug-10614: FROM-less SELECT with a parameter
# ---------------------------------------------------------------------------

async def test_select_parameter_is_described_and_served_as_text(monkeypatch):
    payload, calls = await _run(
        [_parse("SELECT $1 AS p"), _DESCRIBE_S, _SYNC, _bind([b"abc"]), _EXECUTE, _SYNC],
        monkeypatch,
    )
    described, rows, errors = _described_and_rows(payload)
    assert errors == []
    assert described == [[("p", proto.OID_TEXT)]]
    assert rows == [[b"abc"]]
    assert calls == []


async def test_numeric_looking_value_is_served_in_the_described_text_type(monkeypatch):
    """``SELECT $1`` bound to '5' binds as ``SELECT 5`` (an integer); asyncpg
    decodes with the described TEXT type, so the row must be TEXT bytes."""
    payload, _calls = await _run(
        [_parse("SELECT $1"), _DESCRIBE_S, _SYNC, _bind([b"5"]), _EXECUTE, _SYNC],
        monkeypatch,
    )
    described, rows, errors = _described_and_rows(payload)
    assert errors == []
    assert described == [[("?column?", proto.OID_TEXT)]]
    assert rows == [[b"5"]]


async def test_literal_and_parameter_columns(monkeypatch):
    payload, _calls = await _run(
        [_parse("SELECT 'lit' AS t, $1 AS p"), _DESCRIBE_S, _SYNC,
         _bind([b"abc"]), _EXECUTE, _SYNC],
        monkeypatch,
    )
    described, rows, errors = _described_and_rows(payload)
    assert errors == []
    assert described == [[("t", proto.OID_TEXT), ("p", proto.OID_TEXT)]]
    assert rows == [[b"lit", b"abc"]]


@pytest.mark.parametrize("sql, declared, value, column", [
    ('SELECT $1::"char"', [], b"a", ("char", 18)),
    ('SELECT CAST($1 AS pg_catalog."char") AS c', [], b"a", ("c", 18)),
    ("SELECT $1 AS c", [18], b"a", ("c", 18)),
    ("SELECT $1::char", [], b"a", ("bpchar", 1042)),
])
async def test_parameter_cast_to_char_has_the_postgresql_type(monkeypatch, sql, declared, value, column):
    """Bug-13387: quoted "char" is its own type; bare char is character(1)."""
    payload, calls = await _run(
        [_parse(sql, declared), _DESCRIBE_S, _SYNC, _bind([value]), _EXECUTE, _SYNC],
        monkeypatch,
    )
    described, rows, errors = _described_and_rows(payload)
    assert errors == []
    assert _parameter_descriptions(payload) == [[column[1]]]
    assert described == [[column]]
    assert rows == [[value]]
    assert calls == []


@pytest.mark.parametrize("sql, value, oid, result", [
    ("SELECT 1 + $1 AS s", struct.pack("!i", 41), proto.OID_INT4, struct.pack("!i", 42)),
    ("SELECT $1 * .5 AS s", struct.pack("!hhHhh", 1, 0, 0, 0, 4),
     proto.OID_NUMERIC, struct.pack("!hhHhh", 1, 0, 0, 1, 2)),
])
async def test_parameter_type_inferred_from_arithmetic(monkeypatch, sql, value, oid, result):
    """Bug-10614 / Bug-13388 / Bug-13392: the other operand fixes arithmetic."""
    payload, _calls = await _run(
        [_parse(sql), _DESCRIBE_S, _SYNC, _bind([value]), _EXECUTE, _SYNC],
        monkeypatch,
    )
    described, rows, errors = _described_and_rows(payload)
    assert errors == []
    assert _parameter_descriptions(payload) == [[oid]]
    assert described == [[("s", oid)]]
    assert rows == [[result]]


@pytest.mark.parametrize("cold", [False, True])
async def test_model_column_types_parameter_from_governed_field_list(monkeypatch, cold):
    """Bug-13388: the first Parse loads its field list before fixing OIDs."""
    sql = "SELECT revenue FROM modelx WHERE revenue > $1"
    loads = []

    def configure(server):
        if cold:
            class Deferred:
                async def load(self):
                    loads.append("modelx")
                    return _COLUMNS

            server._lazy_catalogue = True
            server._deferred_columns = {"modelx": Deferred()}
            server._table_columns = {"modelx": []}

    payload, calls = await _run(
        [_parse(sql), _DESCRIBE_S, _SYNC], monkeypatch, configure=configure,
    )
    assert _parameter_descriptions(payload) == [[proto.OID_NUMERIC]]
    assert calls == []
    assert loads == (["modelx"] if cold else [])


async def test_unconfirmed_governed_field_list_does_not_type_parameter(monkeypatch):
    """Bug-13388: a failed freshness check falls back to text without a Parse error."""
    async def unavailable(*args, **kwargs):
        raise RuntimeError("Metadata service unavailable")

    def configure(server):
        server._catalogue_built_at = float("-inf")
        server._catalogue_metadata_revision = ("model-1", "v0")
        monkeypatch.setattr("src.jdbc.server.fetch_model_metadata", unavailable)

    sql = "SELECT region FROM modelx WHERE revenue > $1"
    payload, calls = await _run(
        [_parse(sql), _DESCRIBE_S, _SYNC], monkeypatch, configure=configure,
    )
    assert _parameter_descriptions(payload) == [[proto.OID_TEXT]]
    assert all(kind != "E" for kind, _body in _frames(payload))
    assert calls == []


async def test_declared_parameter_does_not_need_model_field_revalidation(monkeypatch):
    """Bug-13388: an explicit client OID has authority without a model type lookup."""
    async def unexpected_refresh(*, force=False):
        raise AssertionError("declared parameter must not read the model field list")

    def configure(server):
        monkeypatch.setattr(server, "_refresh_catalogue_if_stale", unexpected_refresh)

    sql = "SELECT region FROM modelx WHERE revenue > $1"
    payload, calls = await _run(
        [_parse(sql, [proto.OID_INT4]), _DESCRIBE_S, _SYNC],
        monkeypatch, configure=configure,
    )
    assert _parameter_descriptions(payload) == [[proto.OID_INT4]]
    assert all(kind != "E" for kind, _body in _frames(payload))
    assert calls == []


@pytest.mark.parametrize("where, expected", [
    ("a.sal > $1", proto.OID_INT4),
    ("b.sal > $1", proto.OID_NUMERIC),
    ("sal > $1", proto.OID_TEXT),
    ("b.revenue > $1", proto.OID_NUMERIC),
    ("revenue > $1", proto.OID_NUMERIC),
    ("missing > $1", proto.OID_TEXT),
])
async def test_parameter_column_resolves_in_its_relation_scope(monkeypatch, where, expected):
    """Bug-13388: aliases select their relation; ambiguous names supply no type."""
    columns = {
        "modelx": [{"name": "sal", "data_type": "integer"}],
        "modely": [
            {"name": "sal", "data_type": "numeric"},
            {"name": "revenue", "data_type": "numeric"},
        ],
    }
    sql = f"SELECT a.sal FROM modelx a JOIN modely b ON TRUE WHERE {where}"
    payload, calls = await _run([_parse(sql), _DESCRIBE_S, _SYNC], monkeypatch, columns=columns)
    assert _parameter_descriptions(payload) == [[expected]]
    assert calls == []


@pytest.mark.parametrize("predicate", [
    "sal IN ($1, $2)",
    "sal BETWEEN $1 AND $2",
])
async def test_in_and_between_use_compared_column_type(monkeypatch, predicate):
    """Bug-13388: membership and range uses read the governed field type."""
    columns = [{"name": "sal", "data_type": "integer"}]
    sql = f"SELECT sal FROM modelx WHERE {predicate}"
    payload, calls = await _run([_parse(sql), _DESCRIBE_S, _SYNC], monkeypatch, columns=columns)
    assert _parameter_descriptions(payload) == [[proto.OID_INT4, proto.OID_INT4]]
    assert calls == []


async def test_function_argument_without_fixed_signature_falls_through(monkeypatch):
    """Bug-13388: ABS alone does not invent a parameter signature."""
    payload, calls = await _run([_parse("SELECT abs($1)"), _DESCRIBE_S, _SYNC], monkeypatch)
    assert _parameter_descriptions(payload) == [[proto.OID_TEXT]]
    assert calls == []


@pytest.mark.parametrize("sql, oid", [
    ("SELECT $1 + NULL", proto.OID_TEXT),
    ("SELECT $1 = NULL", proto.OID_TEXT),
    ("SELECT $1 = TRUE", proto.OID_BOOL),
    ("SELECT $1 = *", proto.OID_TEXT),
    ("SELECT $1 = ?", proto.OID_TEXT),
    ("SELECT $1 + INTERVAL '1 day'", proto.OID_TEXT),
    ("SELECT $1 = (SELECT 1)", proto.OID_TEXT),
    ("SELECT $1 = CASE WHEN TRUE THEN 1 ELSE 2 END", proto.OID_TEXT),
    ("SELECT $1 = COALESCE(1, 2)", proto.OID_TEXT),
    ("SELECT $1 = count(*) FROM modelx", proto.OID_INT8),
    ("SELECT (($1)) + ((1))", proto.OID_INT4),
    ("SELECT $1 = NULL OR $1 = 7", proto.OID_INT4),
])
async def test_prepared_describe_declines_untyped_operands_without_error(monkeypatch, sql, oid):
    """Bug-13388: every encountered AST operand supplies a type or falls through."""
    payload, calls = await _run([_parse(sql), _DESCRIBE_S, _SYNC], monkeypatch)
    assert _parameter_descriptions(payload) == [[oid]]
    assert all(kind != "E" for kind, _body in _frames(payload))
    assert calls == []


async def test_reused_parameter_direct_column_beats_arithmetic_column(monkeypatch):
    """Bug-13388: sal decides $1 in the owner's repeated-use example."""
    columns = [
        {"name": "sal", "kind": "measure", "data_type": "integer"},
        {"name": "comm", "kind": "measure", "data_type": "numeric"},
    ]
    for where in (
        "sal > $1 AND comm > $1 * .5",
        "comm > $1 * .5 AND sal > $1",
    ):
        sql = f"SELECT sal FROM modelx WHERE {where}"
        payload, calls = await _run(
            [_parse(sql), _DESCRIBE_S, _SYNC], monkeypatch, columns=columns,
        )
        assert _parameter_descriptions(payload) == [[proto.OID_INT4]]
        assert calls == []


async def test_reused_parameter_numeric_columns_keep_first_direct_type(monkeypatch):
    """Bug-13388: compatible numeric uses keep the first direct column's OID."""
    columns = [
        {"name": "sal", "kind": "measure", "data_type": "integer"},
        {"name": "comm", "kind": "measure", "data_type": "numeric"},
        {"name": "rate", "kind": "measure", "data_type": "float8"},
    ]
    for where, oid in (
        ("comm > $1 AND sal > $1", proto.OID_NUMERIC),
        ("comm > $1 * .5 AND sal > $1 AND comm > $1", proto.OID_INT4),
        ("rate > $1 AND sal > $1", proto.OID_FLOAT8),
    ):
        sql = f"SELECT sal FROM modelx WHERE {where}"
        payload, calls = await _run(
            [_parse(sql), _DESCRIBE_S, _SYNC], monkeypatch, columns=columns,
        )
        assert _parameter_descriptions(payload) == [[oid]]
        assert calls == []


async def test_reused_parameter_numeric_and_text_falls_back_to_text(monkeypatch):
    """Bug-13388: incompatible model types fall back and reach the router."""
    sql = "SELECT revenue FROM modelx WHERE revenue > $1 AND region = $1"
    payload, calls = await _run(
        [_parse(sql), _DESCRIBE_S, _SYNC, _bind([b"1"]), _EXECUTE, _SYNC],
        monkeypatch, router_result=QueryRouterError("router bind rejected", 422),
    )
    assert _parameter_descriptions(payload) == [[proto.OID_TEXT]]
    assert all(b"C42P08\x00" not in body for kind, body in _frames(payload) if kind == "E")
    assert calls == ["SELECT revenue FROM modelx WHERE revenue > '1' AND region = '1'"]


async def test_two_parameters_keep_their_own_direct_column_types(monkeypatch):
    """Bug-13388: $1 uses sal and $2 uses region despite another $1 use."""
    columns = [
        {"name": "sal", "kind": "measure", "data_type": "integer"},
        {"name": "comm", "kind": "measure", "data_type": "numeric"},
        *_COLUMNS,
    ]
    sql = (
        "SELECT sal FROM modelx WHERE comm > $1 * .5 "
        "AND sal > $1 AND region = $2"
    )
    payload, calls = await _run(
        [_parse(sql), _DESCRIBE_S, _SYNC], monkeypatch, columns=columns,
    )
    assert _parameter_descriptions(payload) == [[proto.OID_INT4, proto.OID_TEXT]]
    assert calls == []


async def test_withheld_column_does_not_beat_fixed_builtin_type(monkeypatch):
    """Bug-13388: a field outside the persona list leaves built-in typing next."""
    sql = (
        "SELECT revenue FROM modelx WHERE customer_id = $1 "
        "AND revenue > $1 * .5 AND current_user = $1"
    )
    payload, calls = await _run([_parse(sql), _DESCRIBE_S, _SYNC], monkeypatch)
    assert _parameter_descriptions(payload) == [[19]]
    assert calls == []


async def test_column_outside_persona_field_list_falls_back_to_text(monkeypatch):
    """Bug-13388: the router field list omits a withheld column; SQL still reaches it."""
    sql = "SELECT revenue FROM modelx WHERE customer_id = $1"
    payload, calls = await _run(
        [_parse(sql), _DESCRIBE_S, _SYNC, _bind([b"42"]), _EXECUTE, _SYNC],
        monkeypatch,
        columns=_COLUMNS,
        router_result=QueryRouterError("column is not in the persona field list", 403),
    )
    assert _parameter_descriptions(payload) == [[proto.OID_TEXT]]
    assert calls == ["SELECT revenue FROM modelx WHERE customer_id = '42'"]


@pytest.mark.parametrize("sql, oid", [
    ("SELECT count(*) AS n FROM modelx HAVING count(*) > $1 + 1", proto.OID_INT8),
    ("SELECT current_user = $1", 19),
])
async def test_fixed_builtin_result_types_parameter(monkeypatch, sql, oid):
    """Bug-13388: fixed PostgreSQL built-in result types win at Describe."""
    payload, calls = await _run([_parse(sql), _DESCRIBE_S, _SYNC], monkeypatch)
    assert _parameter_descriptions(payload) == [[oid]]
    assert calls == []


async def test_plain_parameter_context_binds_numeric_looking_text_as_text(monkeypatch):
    """Bug-13388: without a typed context, Bind keeps a text value quoted."""
    sql = "SELECT region FROM modelx WHERE $1 IS NOT NULL"
    payload, calls = await _run(
        [_parse(sql), _DESCRIBE_S, _SYNC, _bind([b"42"]), _EXECUTE, _SYNC],
        monkeypatch,
        router_result={"columns": ["region"], "rows": [{"region": "EMEA"}]},
    )
    _, _, errors = _described_and_rows(payload)
    assert errors == []
    assert _parameter_descriptions(payload) == [[proto.OID_TEXT]]
    assert len(calls) == 1 and "'42' IS NOT NULL" in calls[0]


async def test_parameter_type_inferred_from_cast(monkeypatch):
    """Bug-10614 / Bug-13392: cast int4 uses a four-byte binary Bind."""
    payload, _calls = await _run(
        [_parse("SELECT $1::int AS i"), _DESCRIBE_S, _SYNC,
         _bind([struct.pack("!i", 7)]), _EXECUTE, _SYNC],
        monkeypatch,
    )
    described, rows, errors = _described_and_rows(payload)
    assert errors == []
    assert described == [[("i", proto.OID_INT4)]]
    assert rows == [[struct.pack("!i", 7)]]


async def test_declared_parameter_type_is_the_column_type(monkeypatch):
    """pgjdbc declares the parameter type at Parse (setInt -> int4)."""
    payload, _calls = await _run(
        [_parse("SELECT $1", [proto.OID_INT4]), _DESCRIBE_S, _SYNC,
         _bind([struct.pack("!i", 9)]), _EXECUTE, _SYNC],
        monkeypatch,
    )
    described, rows, errors = _described_and_rows(payload)
    assert errors == []
    assert described == [[("?column?", proto.OID_INT4)]]
    assert rows == [[struct.pack("!i", 9)]]


async def test_parameterised_catalogue_count_is_described_as_one_column(monkeypatch):
    """A catalogue SELECT with a Bind parameter must not Describe as NoData.

    asyncpg keeps the statement description. ``SELECT count(*) FROM
    information_schema.tables WHERE table_name = $1`` returns one column;
    describing zero columns is the ProtocolError "result row has 1 column,
    description has 0".
    """
    sql = "SELECT count(*) FROM information_schema.tables WHERE table_name = $1"
    payload, calls = await _run(
        [_parse(sql), _DESCRIBE_S, _SYNC, _bind([b"modelx"]), _EXECUTE, _SYNC],
        monkeypatch,
    )
    described, rows, errors = _described_and_rows(payload)
    assert errors == []
    assert described and len(described[0]) == 1
    assert rows and len(rows[0]) == 1
    assert calls == []


@pytest.mark.parametrize("projection,oid,expected,fmt", [
    ("status", proto.OID_INT4, 1, "!i"),
    ("CAST(status AS BIGINT)", proto.OID_INT8, 1, "!q"),
    ("CAST(value AS REAL)", proto.OID_FLOAT4, 1.25, "!f"),
    ("CAST(value AS DOUBLE PRECISION)", proto.OID_FLOAT8, 1.25, "!d"),
])
async def test_nested_kpi_describe_matches_binary_execute(monkeypatch, projection, oid, expected, fmt):
    """F4: nested scorecards retain evaluator widths in prepared descriptions."""
    from decimal import Decimal

    server = _make_server()
    columns = [{"name": "value", "data_type": "numeric"}, {"name": "status", "data_type": "int4"}]
    server._table_columns["modelx$KPIs"] = columns
    server._table_model_id["modelx$KPIs"] = "model-1"
    monkeypatch.setattr(__import__(__name__, fromlist=["_make_server"]), "_make_server", lambda source_system=None: server)
    sql = f'SELECT x FROM (SELECT {projection} AS x FROM "modelx$KPIs") s'
    payload, calls = await _run(
        [_parse(sql), _DESCRIBE_S, _SYNC, _bind([]), _EXECUTE, _SYNC], monkeypatch,
        router_result={"columns": ["value", "status"], "rows": [{"value": Decimal("1.25"), "status": 1}]},
    )
    described, rows, errors = _described_and_rows(payload)
    assert errors == [] and len(calls) == 1
    assert described == [[("x", oid)]]
    assert rows == [[struct.pack(fmt, expected)]]


@pytest.mark.parametrize("value,expected", [(1, b"t"), (-1, b"f"), (None, None)])
def test_kpi_boolean_projection_has_boolean_text_wire_value(value, expected):
    """F3: the declared Boolean column carries Boolean text, including NULL."""
    server = _make_server()
    _, rows, error = evaluate_kpi_query(
        'SELECT value > 0 AS positive FROM "modelx$KPIs"',
        [{"name": "value", "type": "numeric"}], [[value]],
    )
    assert error is None
    assert _data_row(proto.data_row(rows[0], [0], [proto.OID_BOOL])[5:]) == [expected]


@pytest.mark.parametrize("binary_results", [False, True])
async def test_cached_kpi_numeric_and_formatted_value_reach_jdbc_together(monkeypatch, binary_results):
    """F11 / Bug-12397: cached REST decimal text and its label survive JDBC."""
    from decimal import Decimal

    server = _make_server()
    server._table_columns["modelx$KPIs"] = [
        {"name": "value", "data_type": "numeric"},
        {"name": "formatted_value", "data_type": "text"},
    ]
    server._table_model_id["modelx$KPIs"] = "model-1"
    monkeypatch.setattr(__import__(__name__, fromlist=["_make_server"]), "_make_server", lambda source_system=None: server)
    exact = Decimal("9007199254740993.125")
    label = "$9,007,199,254,740,993.12"
    sql = 'SELECT value, formatted_value FROM "modelx$KPIs"'
    payload, calls = await _run(
        [_parse(sql), _DESCRIBE_S, _SYNC, _bind([], binary_results), _EXECUTE, _SYNC],
        monkeypatch,
        router_result={"columns": ["value", "formatted_value"],
                       "rows": [{"value": str(exact), "formatted_value": label}]},
    )
    described, rows, errors = _described_and_rows(payload)
    assert errors == [] and len(calls) == 1
    assert described == [[("value", proto.OID_NUMERIC), ("formatted_value", proto.OID_TEXT)]]
    encoded = proto.data_row([exact, label], [int(binary_results)] * 2, [proto.OID_NUMERIC, proto.OID_TEXT])
    assert rows == [_data_row(encoded[5:])]
