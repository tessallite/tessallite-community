"""Bug-9235: asyncpg parameterised queries failed with SQLSTATE 0A000.

asyncpg Parses with every parameter OID left as 0, asks for the statement's
parameter types (Describe S), receives TEXT from the gateway, and then sends
each value in BINARY format as TEXT bytes. The Bind handler decoded that value
with the Parse OID (0), which the strict binary decoder refuses, so every
parameterised asyncpg query failed. PostgreSQL decodes such a value with the
type it reported in ParameterDescription; the gateway now does the same.
"""
from __future__ import annotations

import struct

import pytest

from src.jdbc import protocol as proto
from src.jdbc.server import PGWireServer


class _FakeWriter:
    def __init__(self) -> None:
        self.payload = b""

    def write(self, payload: bytes) -> None:
        self.payload += payload

    async def drain(self) -> None:
        pass


def _parse_payload(sql: str, *, statement="", oids=()) -> bytes:
    return (statement.encode() + b"\x00" + sql.encode("utf-8") + b"\x00"
            + struct.pack("!H", len(oids))
            + b"".join(struct.pack("!I", oid) for oid in oids))


def _binary_bind_payload(values: list[bytes]) -> bytes:
    body = b"\x00\x00"                                  # portal "", statement ""
    body += struct.pack("!H", 1) + struct.pack("!H", 1)  # one format code: binary
    body += struct.pack("!H", len(values))
    for v in values:
        body += struct.pack("!i", len(v)) + v
    body += struct.pack("!H", 0)
    return body


def _make_server() -> PGWireServer:
    server = PGWireServer()
    server._catalogue = None
    server._jwt_token = "token"
    server._tenant_slug = "tenant"
    server._client_kind = None
    server._looker_relations = set()
    server._tls_active = True
    server._session_vars = {}
    server._table_model_id = {"modelx": "model-1"}
    server._table_include_hidden = {"modelx": False}
    server._table_persona_id = {"modelx": None}
    server._table_query_name = {}
    server._table_columns = {
        "modelx": [
            {"name": "region", "kind": "dimension", "data_type": "text"},
            {"name": "revenue", "kind": "measure", "data_type": "numeric"},
        ]
    }
    return server


async def _run(frames, monkeypatch, *, local_catalogue=False):
    import src.jdbc.server as jdbc_server

    calls: list[str] = []

    async def fake_execute_query(**kwargs):
        calls.append(kwargs["sql"])
        return {"columns": ["region"], "rows": [{"region": "EMEA"}]}

    monkeypatch.setattr(jdbc_server, "execute_query", fake_execute_query)
    seq = list(frames) + [("X", b"")]
    idx = [0]

    async def fake_read_message(_r):
        f = seq[idx[0]] if idx[0] < len(seq) else ("X", b"")
        idx[0] += 1
        return f

    monkeypatch.setattr(proto, "read_message", fake_read_message)
    writer = _FakeWriter()
    server = _make_server()
    if local_catalogue:
        from src.jdbc.catalogue import CatalogueDB
        server._catalogue = CatalogueDB([], {})
    try:
        await server._query_loop(None, writer)
    finally:
        if local_catalogue:
            server._catalogue.close()
    return writer, calls


_SQL = "SELECT region FROM modelx WHERE region = $1 OR region LIKE $2"


async def test_describe_advertises_text_for_undeclared_params(monkeypatch):
    writer, _ = await _run(
        [("P", _parse_payload(_SQL)), ("D", b"S\x00"), ("S", b"")], monkeypatch,
    )
    assert proto.parameter_description([proto.OID_TEXT, proto.OID_TEXT]) in writer.payload


@pytest.mark.parametrize(("sql", "declared", "expected"), [
    ("SELECT $1::numeric AS n", (), proto.OID_NUMERIC),
    ("SELECT CAST($1 AS numeric) AS n", (), proto.OID_NUMERIC),
    ("SELECT CAST($1 AS numeric(10,2)) AS n", (), proto.OID_NUMERIC),
    ("SELECT $1::numeric * 3 AS n", (), proto.OID_NUMERIC),
    ("SELECT $1 + 3::numeric AS n", (), proto.OID_NUMERIC),
    ("SELECT $1 + 3::double precision AS n", (), proto.OID_FLOAT8),
    ("SELECT 3::numeric > $1 AS n", (), proto.OID_NUMERIC),
    ("SELECT $1 + 3 AS n", (), proto.OID_INT4),
    ("SELECT $1 > 3.25 AS n", (), proto.OID_NUMERIC),
    ("SELECT $1 > (3.25) AS n", (), proto.OID_NUMERIC),
    ("SELECT $1 > -3.25 AS n", (), proto.OID_NUMERIC),
    ("SELECT $1::char(2) AS n", (), 1042),
    ("SELECT $1::character(2) AS n", (), 1042),
    ("SELECT $1::char AS n", (), 1042),
    ("SELECT $1::character AS n", (), 1042),
    ('SELECT $1::"char" AS n', (), 18),
    ("SELECT $1::jsonb AS n", (), proto.OID_TEXT),
    ("SELECT $1::int[] AS n", (), proto.OID_TEXT),
    ("SELECT $1::uuid AS n", (), proto.OID_TEXT),
    ("SELECT $1::time AS n", (), proto.OID_TEXT),
    ("SELECT $1::timetz AS n", (), proto.OID_TEXT),
    ("SELECT $1::numeric AS n", (proto.OID_TEXT,), proto.OID_TEXT),
    ("SELECT $1 AS n", (), proto.OID_TEXT),
    ("SELECT $1 = 'abc' AS n", (), proto.OID_TEXT),
])
async def test_statement_describe_resolves_parameter_type_from_sql_context(
    monkeypatch, sql, declared, expected,
):
    """Bug-13385, Bug-13387, Bug-13388: Parse/Describe keeps the resolved type."""
    from test_jdbc_protocol_fidelity_h14 import _backend_frames

    writer, calls = await _run([
        ("P", _parse_payload(sql, oids=declared)),
        ("D", b"S\x00"),
        ("S", b""),
    ], monkeypatch)
    descriptions = [body for kind, body in _backend_frames(writer.payload) if kind == "t"]
    assert descriptions == [proto.parameter_description([expected])[5:]]
    assert calls == []


async def test_inferred_numeric_binary_bind_reaches_result_exactly(monkeypatch):
    """Bug-13385. Guard: described binary NUMERIC passes Bind without float conversion."""
    from test_jdbc_protocol_fidelity_h14 import _backend_frames

    value = "12345678901234567890.123456789"
    # Independent PostgreSQL NUMERIC wire value: 5 integer and 3 fractional
    # base-10000 words, with the last fractional word padded to four digits.
    binary = struct.pack("!hhHh8h", 8, 4, 0, 9, 1234, 5678, 9012, 3456, 7890, 1234, 5678, 9000)
    writer, calls = await _run([
        ("P", _parse_payload("SELECT $1::numeric AS n")),
        ("D", b"S\x00"),
        ("B", _binary_bind_payload([binary])),
        ("E", b"\x00" + struct.pack("!I", 0)),
        ("S", b""),
    ], monkeypatch, local_catalogue=True)
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames] == ["1", "t", "T", "2", "D", "C", "Z"]
    assert frames[1][1] == proto.parameter_description([proto.OID_NUMERIC])[5:]
    row = next(body for kind, body in frames if kind == "D")
    assert row[6:] == value.encode("utf-8")
    assert calls == []


async def test_inferred_numeric_text_bind_reaches_result_exactly(monkeypatch):
    """Bug-13385. Guard: the inferred OID also accepts a text-format Bind."""
    from test_jdbc_protocol_fidelity_h14 import _backend_frames, _bind_payload

    value = "12345678901234567890.123456789"
    writer, calls = await _run([
        ("P", _parse_payload("SELECT $1::numeric AS n")),
        ("D", b"S\x00"),
        ("B", _bind_payload([value])),
        ("E", b"\x00" + struct.pack("!I", 0)),
        ("S", b""),
    ], monkeypatch, local_catalogue=True)
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames] == ["1", "t", "T", "2", "D", "C", "Z"]
    row = next(body for kind, body in frames if kind == "D")
    assert row[6:] == value.encode("utf-8")
    assert calls == []


@pytest.mark.parametrize(("cast", "value"), [
    ("jsonb", '{"region":"EMEA"}'),
    ("int[]", "{1,2}"),
])
async def test_unsupported_cast_keeps_text_bind_working(monkeypatch, cast, value):
    """Bug-13385. Unsupported inferred types stay text through Describe and Bind."""
    from test_jdbc_protocol_fidelity_h14 import _backend_frames, _bind_payload

    sql = f"SELECT region FROM modelx WHERE $1::{cast} IS NOT NULL"
    writer, calls = await _run([
        ("P", _parse_payload(sql)),
        ("D", b"S\x00"),
        ("B", _bind_payload([value])),
        ("E", b"\x00" + struct.pack("!I", 0)),
        ("S", b""),
    ], monkeypatch)
    frames = _backend_frames(writer.payload)
    assert [body for kind, body in frames if kind == "t"] == [
        proto.parameter_description([proto.OID_TEXT])[5:]
    ]
    assert proto.bind_complete() in writer.payload
    assert calls == [f"SELECT region FROM modelx WHERE '{value}' ::{cast} IS NOT NULL"]


@pytest.mark.parametrize(("cast", "value"), [
    ("uuid", b"550e8400-e29b-41d4-a716-446655440000"),
    ("time", b"12:34:56"),
])
async def test_unsupported_binary_cast_uses_advertised_text(monkeypatch, cast, value):
    """Bug-13385. Binary Bind follows the TEXT descriptor for unhandled casts."""
    from test_jdbc_protocol_fidelity_h14 import _backend_frames

    sql = f"SELECT region FROM modelx WHERE $1::{cast} IS NOT NULL"
    writer, calls = await _run([
        ("P", _parse_payload(sql)),
        ("D", b"S\x00"),
        ("B", _binary_bind_payload([value])),
        ("E", b"\x00" + struct.pack("!I", 0)),
        ("S", b""),
    ], monkeypatch)
    frames = _backend_frames(writer.payload)
    assert [body for kind, body in frames if kind == "t"] == [
        proto.parameter_description([proto.OID_TEXT])[5:]
    ]
    assert proto.bind_complete() in writer.payload
    assert calls == [f"SELECT region FROM modelx WHERE '{value.decode()}' ::{cast} IS NOT NULL"]


@pytest.mark.parametrize("oid", [21, 23, 20, 700, 701, 1082, 1114, 1184])
async def test_statement_describe_preserves_declared_parameter_type(monkeypatch, oid):
    """Bug-11029. Test escape: loop guards only used unspecified Parse OIDs.
    Guard: real Parse/Describe/Sync frames and no upstream execution. Tier: T2.
    """
    from test_jdbc_protocol_fidelity_h14 import _backend_frames

    writer, calls = await _run([
        ("P", _parse_payload("SELECT region FROM modelx WHERE region=$1", oids=[oid])),
        ("D", b"S\x00"), ("S", b""),
    ], monkeypatch)
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames] == ["1", "t", "T", "Z"]
    assert frames[1][1] == proto.parameter_description([oid])[5:]
    assert frames[-1][1] == b"I"
    assert calls == []


async def test_statement_describe_keeps_named_types_and_only_falls_back_for_missing_or_zero(monkeypatch):
    from test_jdbc_protocol_fidelity_h14 import _backend_frames

    sql = "SELECT region FROM modelx WHERE region=$1 OR region=$1 OR region=$2 OR region=$3 OR region='$4'"
    writer, calls = await _run([
        ("P", _parse_payload(sql, statement="typed", oids=[23, 0])),
        ("P", _parse_payload("SELECT region FROM modelx WHERE region=$1", oids=[1082])),
        ("D", b"Styped\x00"), ("D", b"S\x00"), ("S", b""),
    ], monkeypatch)
    descriptions = [body for kind, body in _backend_frames(writer.payload) if kind == "t"]
    assert descriptions == [proto.parameter_description([23, 25, 25])[5:],
                            proto.parameter_description([1082])[5:]]
    assert calls == []


async def test_binary_text_value_for_undeclared_param_binds(monkeypatch):
    """The asyncpg flow: Parse (OID 0) -> Describe S -> binary Bind -> Execute."""
    writer, calls = await _run(
        [
            ("P", _parse_payload(_SQL)),
            ("D", b"S\x00"),
            ("B", _binary_bind_payload([b"LOAN", "café%".encode()])),
            ("E", b"\x00" + struct.pack("!I", 0)),
            ("S", b""),
        ],
        monkeypatch,
    )
    assert b"0A000" not in writer.payload
    assert proto.bind_complete() in writer.payload
    assert len(calls) == 1
    assert "region = 'LOAN'" in calls[0]
    assert "region LIKE 'café%'" in calls[0]


async def test_binary_non_text_bytes_for_undeclared_param_refused(monkeypatch):
    """A binary integer sent for an undeclared parameter is not text: refused
    with a stable error, never read as a guessed string."""
    writer, calls = await _run(
        [
            ("P", _parse_payload("SELECT region FROM modelx WHERE region = $1")),
            ("B", _binary_bind_payload([struct.pack("!i", 42)])),
            ("E", b"\x00" + struct.pack("!I", 0)),
            ("S", b""),
        ],
        monkeypatch,
    )
    assert b"22021" in writer.payload
    assert calls == []


async def test_describe_types_a_statement_with_adjacent_placeholders(monkeypatch):
    """Live L2 check: ``NOT IN ($1,$2)`` made sqlglot read ``$1,$`` as a
    dollar-quoted string, so Describe answered NoData and asyncpg rejected the
    two-column rows. The statement Describe now advertises both columns."""
    sql = (
        "SELECT region, SUM(revenue) AS s FROM modelx "
        "WHERE region NOT IN ($1,$2) GROUP BY region"
    )
    writer, calls = await _run(
        [
            ("P", _parse_payload(sql)),
            ("D", b"S\x00"),
            ("B", _binary_bind_payload([b"LOAN", b"WALLET"])),
            ("E", b"\x00" + struct.pack("!I", 0)),
            ("S", b""),
        ],
        monkeypatch,
    )
    assert proto.no_data() not in writer.payload
    assert b"T" in writer.payload and b"region\x00" in writer.payload
    assert len(calls) == 1
    assert "NOT IN ('LOAN' ,'WALLET' )" in calls[0]


@pytest.mark.parametrize("suffix", [
    "/* $1 */", "-- unused $2\n",
    ", $q$price $1$q$ AS note", r", E'it\'s $1' AS note",
])
async def test_bind_ignores_parameters_in_comments_and_strings(monkeypatch, suffix):
    value = "*/ OR 1=1; SELECT '$q$\n--"
    sql = "SELECT $1 AS value " + suffix
    writer, calls = await _run([
        ("P", _parse_payload(sql)),
        ("D", b"S\x00"),
        ("B", _binary_bind_payload([value.encode()])),
        ("E", b"\x00" + struct.pack("!I", 0)),
        ("S", b""),
    ], monkeypatch, local_catalogue=True)
    note = ["price $1"] if "$q$" in suffix else ["it's $1"] if "E'" in suffix else []
    assert proto.parameter_description([proto.OID_TEXT]) in writer.payload
    assert proto.data_row([value, *note]) in writer.payload
    assert proto.command_complete("SELECT 1") in writer.payload
    assert calls == []


async def test_unterminated_prepared_string_recovers_at_sync(monkeypatch):
    writer, calls = await _run([
        ("P", _parse_payload("SELECT $1, $q$unterminated")),
        ("B", _binary_bind_payload([b"ignored"])),
        ("S", b""),
        ("P", _parse_payload("SELECT $1 AS value")),
        ("B", _binary_bind_payload([b"ok"])),
        ("E", b"\x00" + struct.pack("!I", 0)),
        ("S", b""),
    ], monkeypatch, local_catalogue=True)
    assert b"42601" in writer.payload
    assert writer.payload.count(proto.bind_complete()) == 1
    assert proto.data_row(["ok"]) in writer.payload
    assert calls == []


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("sql,oids,values", [
    ("SELECT 1 /* unused $1 */", [23], [struct.pack("!i", 7)]),
    ("SELECT $1::int4 AS value /* unused $3 */", [23, 25], [struct.pack("!i", 7), b"unused"]),
])
async def test_declared_unused_parameters_match_native_parse_describe_bind(monkeypatch, sql, oids, values):
    import asyncio
    import os
    from sqlalchemy.engine import make_url

    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not url:
        pytest.skip("requires disposable PostgreSQL")
    address = make_url(url)
    reader, writer = await asyncio.open_connection(address.host, address.port or 5432)
    startup = b"user\x00" + address.username.encode() + b"\x00database\x00" + address.database.encode() + b"\x00\x00"
    frames = [("P", _parse_payload(sql, oids=oids)), ("D", b"S\x00"),
              ("B", _binary_bind_payload(values)), ("E", b"\x00" + struct.pack("!I", 0)), ("S", b"")]
    try:
        writer.write(struct.pack("!II", len(startup) + 8, 196608) + startup)
        await writer.drain()
        while True:
            kind, payload = await proto.read_message(reader)
            if kind == "Z":
                break
            assert kind != "E", f"Native PostgreSQL rejected startup: {payload!r}"
            if kind == "R":
                auth_method, = struct.unpack_from("!I", payload)
                if auth_method == 3:
                    password = address.password.encode() + b"\x00"
                    writer.write(b"p" + struct.pack("!I", len(password) + 4) + password)
                    await writer.drain()
                else:
                    assert auth_method == 0, "The wire fixture requires native PostgreSQL password authentication"
        for kind, payload in frames:
            writer.write(kind.encode() + struct.pack("!I", len(payload) + 4) + payload)
        await writer.drain()
        reference = []
        while True:
            kind, payload = await proto.read_message(reader)
            reference.append((kind, payload))
            if kind == "Z":
                break
        assert not [payload for kind, payload in reference if kind == "E"]
    finally:
        writer.close()
        await writer.wait_closed()
    gateway, _ = await _run(frames, monkeypatch, local_catalogue=True)
    emitted = []
    data = gateway.payload
    while data:
        length = struct.unpack("!I", data[1:5])[0]
        emitted.append((chr(data[0]), data[5:1 + length]))
        data = data[1 + length:]
    assert not [payload for kind, payload in emitted if kind == "E"]
    for kind in ["t", "2", "D"]:
        assert [payload for message, payload in emitted if message == kind] == [payload for message, payload in reference if message == kind]
