"""H14 — JDBC gateway protocol fidelity.

F-001-01: a parameterised extended-protocol query must execute exactly once.
F-001-02: result columns must carry real PostgreSQL type OIDs (not all TEXT).
"""
from __future__ import annotations

import asyncio
import struct
import time
from datetime import datetime, timezone

import pytest

from src.jdbc import protocol as proto
from src.jdbc.server import PGWireServer, _map_type_oid


# ---------------------------------------------------------------------------
# Fake stream reader/writer driving the extended-query loop end to end
# ---------------------------------------------------------------------------


class _FakeReader:
    """Feeds a fixed sequence of (type_char, payload) frames into _query_loop."""

    def __init__(self, frames: list[tuple[str, bytes]]) -> None:
        # Trailing Terminate so the loop returns cleanly.
        self._frames = frames + [("X", b"")]
        self._idx = 0

    async def readexactly(self, n: int) -> bytes:  # pragma: no cover - unused
        raise AssertionError("loop should consume via read_message stub")


class _FakeWriter:
    def __init__(self) -> None:
        self.payload = b""

    def write(self, payload: bytes) -> None:
        self.payload += payload

    async def drain(self) -> None:
        pass


def _bind_payload(params: list[str | bytes | None], *, portal="", stmt="",
                  format_codes=(), result_formats=()) -> bytes:
    # portal\0 stmt\0 fmt_count(0) param_count params... result_fmt_count(0)
    body = portal.encode() + b"\x00" + stmt.encode() + b"\x00"
    body += struct.pack("!H", len(format_codes))
    for code in format_codes:
        body += struct.pack("!H", code)
    body += struct.pack("!H", len(params))
    for p in params:
        if p is None:
            body += struct.pack("!i", -1)
        else:
            enc = p if isinstance(p, bytes) else p.encode("utf-8")
            body += struct.pack("!I", len(enc)) + enc
    body += struct.pack("!H", len(result_formats))
    for code in result_formats:
        body += struct.pack("!H", code)
    return body


def _parse_payload(sql: str, stmt: str = "", param_oids=()) -> bytes:
    return (stmt.encode() + b"\x00" + sql.encode() + b"\x00"
            + struct.pack("!H", len(param_oids))
            + b"".join(struct.pack("!I", oid) for oid in param_oids))


def _backend_frames(payload: bytes) -> list[tuple[str, bytes]]:
    frames = []
    while payload:
        size = struct.unpack("!I", payload[1:5])[0]
        frames.append((chr(payload[0]), payload[5:1 + size]))
        payload = payload[1 + size:]
    return frames


async def _run_loop(server: PGWireServer, frames: list[tuple[str, bytes]],
                    portal_observations=None, on_read=None) -> _FakeWriter:
    writer = _FakeWriter()
    reader = _FakeReader(frames)

    seq = list(reader._frames)
    it = iter(seq)

    async def _read_message(_reader):
        if portal_observations is not None:
            # Observe the real loop's private state between frontend messages;
            # do not substitute portal admission/publication logic.
            import inspect
            from copy import deepcopy
            portal_observations.append(deepcopy(inspect.currentframe().f_back.f_locals["_portals"]))
        if on_read is not None:
            on_read()
        return next(it)

    # Patch protocol.read_message used inside _query_loop.
    import src.jdbc.server as srv

    orig = srv.proto.read_message
    srv.proto.read_message = _read_message  # type: ignore[assignment]
    try:
        await server._query_loop(reader, writer)
    finally:
        srv.proto.read_message = orig  # type: ignore[assignment]
    return writer


def _make_server(monkeypatch, call_counter: list, columns, rows):
    server = PGWireServer()
    server._jwt_token = "token"
    server._tenant_slug = "tenant"
    server._table_model_id = {"modelx": "m1"}
    server._table_include_hidden = {"modelx": False}
    server._table_persona_id = {"modelx": None}
    server._table_query_name = {}
    server._table_columns = {
        "modelx": [
            {"name": "region", "data_type": "text"},
            {"name": "revenue", "data_type": "numeric"},
            {"name": "txn_count", "data_type": "bigint"},
            {"name": "business_date", "data_type": "date"},
        ]
    }

    async def fake_execute(*_args, **kwargs):
        call_counter.append(kwargs.get("sql"))
        return {"columns": columns, "rows": rows}

    monkeypatch.setattr("src.jdbc.server.execute_query", fake_execute)

    async def live_revision(*_args):
        return ("m1", "current"), None, None

    monkeypatch.setattr("src.jdbc.server.router_client.current_metadata_revision", live_revision)
    server._catalogue_metadata_revision = ("m1", "current")
    return server


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_bind", [False, True])
@pytest.mark.parametrize("values,input_formats,output_formats,code", [
    ([], [], [], "08P01"),
    (["LATAM", "NA"], [], [], "08P01"),
    (["LATAM"], [2], [], "22023"),
    ([None], [2], [], "22023"),
    (["LATAM"], [0, 1], [], "08P01"),
    ([None], [0, 1], [], "08P01"),
    (["LATAM"], [], [0, 1, 0], "08P01"),
])
async def test_malformed_bind_refuses_before_ack_or_portal_replacement_and_recovers(
        monkeypatch, values, input_formats, output_formats, code, prior_bind):
    """Bugs10996/10997. Test escape: successful decoding implied admission.
    Guard: real loop/Bind/portal/Sync, upstream network only stubbed. Tier: T2.
    """
    calls, portals = [], []
    server = _make_server(monkeypatch, calls, ["region", "revenue"], [["EMEA", "500"]])
    messages = [("P", _parse_payload("SELECT region, revenue FROM modelx WHERE region=$1", "target"))]
    if prior_bind:
        messages.append(("B", _bind_payload(["EMEA"], portal="owned", stmt="target")))
    bad_index = len(messages)
    messages += [
        ("B", _bind_payload(values, portal="owned", stmt="target",
                            format_codes=input_formats, result_formats=output_formats)),
        ("D", b"Powned\x00"),
        ("E", b"owned\x00" + struct.pack("!I", 0)),
        ("S", b""),
        ("Q", b"SELECT 1\x00"),
    ]
    writer = await _run_loop(server, messages, portal_observations=portals)
    frames = _backend_frames(writer.payload)
    prefix = ["1"] + (["2"] if prior_bind else [])
    assert [kind for kind, _ in frames] == prefix + ["E", "Z", "T", "D", "C", "Z"]
    assert b"C" + code.encode() + b"\x00" in frames[len(prefix)][1]
    assert frames[len(prefix) + 1][1] == frames[-1][1] == b"I"
    assert calls == []
    assert portals[bad_index] == portals[bad_index + 1]  # no publication or replacement
    assert portals[bad_index + 4] == {}  # Sync clears state
    assert frames[-3][1] == proto.data_row(["1"])[5:]
    assert frames[-2][1] == b"SELECT 1\x00"


@pytest.mark.asyncio
@pytest.mark.parametrize("message,payload", [
    ("P", _parse_payload("SELECT 1", "target")[:-2]),
    ("P", _parse_payload("SELECT 1", "target") + b"\x00"),
    ("B", _bind_payload([], portal="owned", stmt="ready", result_formats=[0])[:-2]),
    ("B", _bind_payload([], portal="owned", stmt="ready")[:-2]),
    ("B", _bind_payload([], portal="owned", stmt="ready") + b"\x00"),
], ids=["no-type-count", "after-types", "missing-format", "no-format-count", "after-formats"])
async def test_a_message_of_the_wrong_length_is_refused(monkeypatch, message, payload):
    """Bug-18386, Bug-18387: an incomplete Parse or Bind was acknowledged."""
    server = _make_server(monkeypatch, [], ["region", "revenue"], [])
    writer = await _run_loop(server, [
        ("P", _parse_payload("SELECT 1", "ready")), (message, payload), ("S", b""),
    ])
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames] == ["1", "E", "Z"]
    assert b"C08P01\x00" in frames[1][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("describe", [False, True])
@pytest.mark.parametrize("rows", [[["EMEA", "500"]], [[None, None]], []])
async def test_invalid_output_format_is_checked_on_tuple_output_not_describe(monkeypatch, describe, rows):
    """Bug-10997: PostgreSQL15 prepares output formats at the first tuple.
    Describe advertises the request; a genuinely empty result never encodes it.
    """
    calls = []
    server = _make_server(monkeypatch, calls, ["region", "revenue"], rows)
    messages = [("P", _parse_payload("SELECT region, revenue FROM modelx")),
                ("B", _bind_payload([], result_formats=[2]))]
    if describe:
        messages.append(("D", b"P\x00"))
    messages += [("E", b"\x00" + struct.pack("!I", 0)), ("S", b""), ("Q", b"SELECT 1\x00")]
    frames = _backend_frames((await _run_loop(server, messages)).payload)
    expected = ["1", "2"] + (["T"] if describe else []) + (["E"] if rows else ["C"])
    assert [kind for kind, _ in frames] == expected + ["Z", "T", "D", "C", "Z"]
    if rows:
        assert b"C22023\x00" in next(body for kind, body in frames if kind == "E")
    else:
        assert next(body for kind, body in frames if kind == "C") == b"SELECT 0\x00"
    if describe:
        assert frames[2][1] == proto.row_description([("region", proto.OID_TEXT),
                                                    ("revenue", proto.OID_NUMERIC)], [2])[5:]
    assert len(calls) == 1
    assert frames[len(expected)][1] == frames[-1][1] == b"I"


@pytest.mark.asyncio
async def test_bind_output_vector_uses_declared_shape_without_analytical_execution(monkeypatch):
    calls, descriptions = [], []
    server = _make_server(monkeypatch, calls, ["region", "revenue"], [["EMEA", "500"]])
    owner = server._describe_columns_for_client

    async def record_description(*args, **kwargs):
        descriptions.append(args[0])
        return await owner(*args, **kwargs)

    monkeypatch.setattr(server, "_describe_columns_for_client", record_description)
    writer = await _run_loop(server, [
        ("P", _parse_payload("SELECT region, revenue FROM modelx")),
        ("B", _bind_payload([], result_formats=[0, 1])),
        ("H", b""), ("S", b""),
    ])
    assert [kind for kind, _ in _backend_frames(writer.payload)] == ["1", "2", "Z"]
    assert len(descriptions) == 1
    assert calls == []


@pytest.mark.asyncio
async def test_bind_unknown_result_shape_refuses_vector_without_executing(monkeypatch):
    calls = []
    server = _make_server(monkeypatch, calls, ["missing", "also_missing"], [])
    writer = await _run_loop(server, [
        ("P", _parse_payload("SELECT missing, also_missing FROM missing_model")),
        ("B", _bind_payload([], result_formats=[0, 1])),
        ("D", b"P\x00"), ("E", b"\x00" + struct.pack("!I", 0)),
        ("S", b""), ("Q", b"SELECT 1\x00"),
    ])
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames] == ["1", "E", "Z", "T", "D", "C", "Z"]
    assert b"C0A000\x00" in frames[1][1]
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("formats", [[], [0], [1], [0, 1]])
async def test_valid_bind_formats_preserve_changed_values_and_typed_shape(monkeypatch, formats):
    import sqlglot
    from sqlglot import exp
    calls, descriptions = [], []
    server = _make_server(monkeypatch, calls, ["region", "revenue"], [])

    async def network_execute(**kwargs):
        # A declared upstream response; inspect the actual dispatched predicate,
        # not a requested SQL spelling or a scripted loop/portal verdict.
        value = sqlglot.parse_one(kwargs["sql"], read="postgres").find(exp.EQ).expression
        member = None if isinstance(value, exp.Null) else value.this
        calls.append(member)
        return {"columns": ["region", "revenue"],
                "rows": [] if member is None else [[member, {"EMEA": "500", "LATAM": "100"}[member]]]}

    monkeypatch.setattr("src.jdbc.server.execute_query", network_execute)
    owner = server._describe_columns_for_client

    async def record_description(*args, **kwargs):
        descriptions.append(args[0])
        return await owner(*args, **kwargs)

    monkeypatch.setattr(server, "_describe_columns_for_client", record_description)
    messages = [("P", _parse_payload("SELECT region, revenue FROM modelx WHERE region=$1", "target"))]
    for member in ("EMEA", "LATAM", None):
        messages += [("B", _bind_payload([member], stmt="target", format_codes=[1], result_formats=formats)),
                     ("D", b"P\x00"), ("E", b"\x00" + struct.pack("!I", 0)), ("S", b"")]
    frames = _backend_frames((await _run_loop(server, messages)).payload)
    assert [kind for kind, _ in frames] == ["1", "2", "T", "D", "C", "Z",
                                           "2", "T", "D", "C", "Z", "2", "T", "C", "Z"]
    assert calls == ["EMEA", "LATAM", None]
    assert len(descriptions) == (3 if len(formats) > 1 else 0)
    expected_shape = [("region", proto.OID_TEXT), ("revenue", proto.OID_NUMERIC)]
    assert [body for kind, body in frames if kind == "T"] == [proto.row_description(expected_shape, formats)[5:]] * 3
    assert [body for kind, body in frames if kind == "D"] == [
        proto.data_row(["EMEA", "500"], formats, [proto.OID_TEXT, proto.OID_NUMERIC])[5:],
        proto.data_row(["LATAM", "100"], formats, [proto.OID_TEXT, proto.OID_NUMERIC])[5:]]
    assert [body for kind, body in frames if kind == "C"] == [b"SELECT 1\x00", b"SELECT 1\x00", b"SELECT 0\x00"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,values", [
    ("SELECT region, revenue FROM modelx WHERE region=$1 OR region=$1 AND '$9'='$9'", ["EMEA"]),
    ("SELECT region, revenue FROM modelx WHERE region='$9'", []),
])
async def test_bind_count_uses_statement_positions_not_oid_or_reference_count(monkeypatch, sql, values):
    calls = []
    server = _make_server(monkeypatch, calls, ["region", "revenue"], [])
    frames = _backend_frames((await _run_loop(server, [
        ("P", _parse_payload(sql)),  # no declared OIDs, including repeated $1
        ("B", _bind_payload(values)), ("E", b"\x00" + struct.pack("!I", 0)), ("S", b""),
    ])).payload)
    assert [kind for kind, _ in frames] == ["1", "2", "C", "Z"]
    assert len(calls) == 1 and frames[-1][1] == b"I"


@pytest.mark.asyncio
async def test_bind_metadata_unavailability_keeps_owner_error_and_sync_recovery(monkeypatch):
    from src.jdbc.server import _MetadataIncomplete
    calls = []
    server = _make_server(monkeypatch, calls, ["region", "revenue"], [])
    server._lazy_catalogue = True
    server._deferred_columns = {"modelx": {}}

    async def metadata_network_unavailable(*_args):
        raise _MetadataIncomplete("Current governed metadata is temporarily unavailable", sqlstate="57P03")

    monkeypatch.setattr(server, "_load_relation_columns", metadata_network_unavailable)
    frames = _backend_frames((await _run_loop(server, [
        ("P", _parse_payload("SELECT region, revenue FROM modelx")),
        ("B", _bind_payload([], result_formats=[0, 1])),
        ("E", b"\x00" + struct.pack("!I", 0)), ("S", b""), ("Q", b"SELECT 1\x00"),
    ])).payload)
    assert [kind for kind, _ in frames] == ["1", "E", "Z", "T", "D", "C", "Z"]
    assert b"C57P03\x00" in frames[1][1] and frames[2][1] == b"I"
    assert calls == []


@pytest.mark.asyncio
async def test_non_result_command_ignores_unused_output_formats_until_execute(monkeypatch):
    calls = []
    server = _make_server(monkeypatch, calls, [], [])
    frames = _backend_frames((await _run_loop(server, [
        ("P", _parse_payload("SET app.test = 'ok'")),
        ("B", _bind_payload([], result_formats=[2, 2, 2])),
        ("D", b"P\x00"), ("E", b"\x00" + struct.pack("!I", 0)), ("S", b""),
    ])).payload)
    assert [kind for kind, _ in frames] == ["1", "2", "n", "C", "Z"]
    assert frames[-2][1] == b"SET\x00" and server._session_vars["app.test"] == "ok"
    assert calls == []


# ---------------------------------------------------------------------------
# F-001-01 — single execution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_without_describe_omits_row_description(monkeypatch):
    """Execute must return rows, not metadata the client never requested."""
    calls = []
    server = _make_server(monkeypatch, calls, columns=["region", "revenue"],
                          rows=[["EMEA", "500"], ["NA", "300"], ["LATAM", "100"]])
    writer = await _run_loop(server, [
        ("P", _parse_payload("SELECT region, revenue FROM modelx")),
        ("B", _bind_payload([])),
        ("E", b"\x00" + struct.pack("!I", 0)),
        ("S", b""),
    ])
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames] == ["1", "2", "D", "D", "D", "C", "Z"]
    assert [body for kind, body in frames if kind == "D"] == [
        b"\x00\x02\x00\x00\x00\x04EMEA\x00\x00\x00\x03500",
        b"\x00\x02\x00\x00\x00\x02NA\x00\x00\x00\x03300",
        b"\x00\x02\x00\x00\x00\x05LATAM\x00\x00\x00\x03100",
    ]
    assert next(body for kind, body in frames if kind == "C") == b"SELECT 3\x00"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_resumed_execute_completion_counts_only_final_fetch(monkeypatch):
    """A suspended portal retains values; final CommandComplete counts its page."""
    calls = []
    server = _make_server(monkeypatch, calls, columns=["region", "revenue"],
                          rows=[["EMEA", "500"], ["NA", "300"], ["LATAM", "100"]])
    writer = await _run_loop(server, [
        ("P", _parse_payload("SELECT region, revenue FROM modelx")),
        ("B", _bind_payload([])),
        ("D", b"P\x00"),
        ("E", b"\x00" + struct.pack("!I", 2)),
        ("E", b"\x00" + struct.pack("!I", 2)),
        ("S", b""),
    ])
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames] == ["1", "2", "T", "D", "D", "s", "D", "C", "Z"]
    description = next(body for kind, body in frames if kind == "T")
    assert description == proto.row_description([
        ("region", proto.OID_TEXT), ("revenue", proto.OID_NUMERIC)])[5:]
    assert [body for kind, body in frames if kind == "D"] == [
        b"\x00\x02\x00\x00\x00\x04EMEA\x00\x00\x00\x03500",
        b"\x00\x02\x00\x00\x00\x02NA\x00\x00\x00\x03300",
        b"\x00\x02\x00\x00\x00\x05LATAM\x00\x00\x00\x03100",
    ]
    assert next(body for kind, body in frames if kind == "C") == b"SELECT 1\x00"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_cursor_pages_across_syncs_inside_a_transaction(monkeypatch):
    """pgJDBC with autocommit off and a fetch size: each page is its own
    Execute + Sync, and the named portal lives until the transaction ends.
    ReadyForQuery reports the transaction block. A finished cursor keeps its
    description and answers SELECT 0: it never runs its query again or
    re-sends rows.
    """
    calls = []
    server = _make_server(monkeypatch, calls, columns=["region", "revenue"],
                          rows=[["EMEA", "500"], ["NA", "300"], ["LATAM", "100"]])
    unnamed_execute = ("E", b"\x00" + struct.pack("!I", 0))
    fetch_page = ("E", b"C_1\x00" + struct.pack("!I", 2))
    writer = await _run_loop(server, [
        ("P", _parse_payload("BEGIN")), ("B", _bind_payload([])), unnamed_execute,
        ("P", _parse_payload("SELECT region, revenue FROM modelx", "S_1")),
        ("B", _bind_payload([], portal="C_1", stmt="S_1")),
        ("D", b"PC_1\x00"),
        fetch_page,
        ("S", b""),
        fetch_page,
        ("S", b""),
        fetch_page,
        ("D", b"PC_1\x00"),
        ("S", b""),
        ("P", _parse_payload("COMMIT")), ("B", _bind_payload([])), unnamed_execute,
        ("S", b""),
        fetch_page,
        ("S", b""),
    ])
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames] == [
        "1", "2", "C", "1", "2", "T", "D", "D", "s", "Z",
        "D", "C", "Z",
        "C", "T", "Z",
        "1", "2", "C", "Z",
        "E", "Z",
    ]
    assert [body for kind, body in frames if kind == "Z"] == [b"T", b"T", b"T", b"I", b"I"]
    assert [body for kind, body in frames if kind == "D"] == [
        b"\x00\x02\x00\x00\x00\x04EMEA\x00\x00\x00\x03500",
        b"\x00\x02\x00\x00\x00\x02NA\x00\x00\x00\x03300",
        b"\x00\x02\x00\x00\x00\x05LATAM\x00\x00\x00\x03100",
    ]
    descriptions = [body for kind, body in frames if kind == "T"]
    assert len(descriptions) == 2 and descriptions[0] == descriptions[1]
    assert [body for kind, body in frames if kind == "C"] == [
        b"BEGIN\x00", b"SELECT 1\x00", b"SELECT 0\x00", b"COMMIT\x00"]
    # COMMIT ended the transaction and closed its cursor.
    assert b"C34000\x00" in next(body for kind, body in frames if kind == "E")
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_open_portal_is_owned_by_its_statement_and_never_rebound(monkeypatch):
    """Binding an open named portal again is refused (42P03), and so is
    preparing its statement's name again (42P05); both leave the cursor
    paging where it was. Closing its prepared statement closes it (34000
    after). The unnamed portal is replaced by a new Bind."""
    calls = []
    server = _make_server(monkeypatch, calls, columns=["region", "revenue"],
                          rows=[["EMEA", "500"], ["NA", "300"], ["LATAM", "100"]])
    fetch_one = ("E", b"C_1\x00" + struct.pack("!I", 1))
    writer = await _run_loop(server, [
        ("P", _parse_payload("BEGIN")), ("B", _bind_payload([])),
        ("E", b"\x00" + struct.pack("!I", 0)),
        ("P", _parse_payload("SELECT region, revenue FROM modelx", "S_1")),
        ("B", _bind_payload([], portal="C_1", stmt="S_1")),
        fetch_one,
        ("S", b""),
        # Two formats match the open cursor but not the incoming statement.
        ("P", _parse_payload("SELECT region FROM modelx", "S_2")),
        ("B", _bind_payload([], portal="C_1", stmt="S_2", result_formats=[0, 1])),
        ("S", b""),
        ("B", _bind_payload([], portal="C_1", stmt="S_1", result_formats=[0, 1])),
        ("S", b""),
        fetch_one,
        ("S", b""),
        ("P", _parse_payload("SELECT region FROM modelx", "S_1")),
        ("S", b""),
        fetch_one,
        ("S", b""),
        ("C", b"SS_1\x00"),
        fetch_one,
        ("S", b""),
        ("P", _parse_payload("SELECT region, revenue FROM modelx")),
        ("B", _bind_payload([])),
        ("B", _bind_payload([])),
        ("E", b"\x00" + struct.pack("!I", 0)),
        ("S", b""),
    ])
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames] == [
        "1", "2", "C", "1", "2", "D", "s", "Z",
        "1", "E", "Z",
        "E", "Z",
        "D", "s", "Z",
        "E", "Z",
        "D", "C", "Z",
        "3", "E", "Z",
        "1", "2", "2", "D", "D", "D", "C", "Z",
    ]
    errors = [body for kind, body in frames if kind == "E"]
    assert [code for body in errors for code in (b"C08P01", b"C42P03", b"C42P05", b"C34000")
            if code + b"\x00" in body] == [b"C08P01", b"C42P03", b"C42P05", b"C34000"]
    rows = [body for kind, body in frames if kind == "D"]
    assert rows[:3] == [
        b"\x00\x02\x00\x00\x00\x04EMEA\x00\x00\x00\x03500",
        b"\x00\x02\x00\x00\x00\x02NA\x00\x00\x00\x03300",
        b"\x00\x02\x00\x00\x00\x05LATAM\x00\x00\x00\x03100",
    ]
    assert len(calls) == 2  # C_1 once, the unnamed portal once


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["rows", "bytes"])
async def test_open_cursors_share_one_allowance(monkeypatch, limit):
    """Each result fits on its own; two held together do not. The second is
    refused (54000) and the first pages on; closing the first, finishing a
    cursor or ending the transaction frees the allowance and the rows
    themselves while the connection stays open. Rows: 3 per result; bytes:
    65 (values, a length word per field and the DataRow framing)."""
    import weakref

    import src.jdbc.server as srv

    if limit == "rows":
        monkeypatch.setattr(srv, "_portal_row_buffer_cap", lambda: 4)
    else:
        monkeypatch.setattr(srv.router_client, "_query_byte_ceiling", lambda: 100)
    calls = []
    server = _make_server(monkeypatch, calls, columns=["region", "revenue"],
                          rows=[["EMEA", "500"], ["NA", "300"], ["LATAM", "100"]])

    class _Rows(list):
        pass

    results = []
    execute = server._execute_for_extended

    async def tracked(sql, **kwargs):
        cols, rows, err = await execute(sql, **kwargs)
        if rows:
            rows = _Rows(rows)
            results.append(weakref.ref(rows))
        return cols, rows, err

    monkeypatch.setattr(server, "_execute_for_extended", tracked)
    alive = []

    def fetch_one(portal):
        return ("E", portal.encode() + b"\x00" + struct.pack("!I", 1))

    unnamed_execute = ("E", b"\x00" + struct.pack("!I", 0))
    writer = await _run_loop(server, [
        ("P", _parse_payload("BEGIN")), ("B", _bind_payload([])), unnamed_execute,
        ("P", _parse_payload("SELECT region, revenue FROM modelx", "S_1")),
        ("B", _bind_payload([], portal="C_1", stmt="S_1")),
        fetch_one("C_1"),
        ("S", b""),
        ("B", _bind_payload([], portal="C_2", stmt="S_1")),
        fetch_one("C_2"),
        ("S", b""),
        fetch_one("C_1"),
        ("C", b"PC_1\x00"),
        ("B", _bind_payload([], portal="C_3", stmt="S_1")),
        fetch_one("C_3"),
        ("E", b"C_3\x00" + struct.pack("!I", 0)),
        ("S", b""),
        ("P", _parse_payload("COMMIT")), ("B", _bind_payload([])), unnamed_execute,
        ("S", b""),
        ("B", _bind_payload([], portal="C_1", stmt="S_1")),
        ("B", _bind_payload([], portal="C_2", stmt="S_1")),
        fetch_one("C_1"),
        fetch_one("C_2"),
        ("S", b""),
    ], on_read=lambda: alive.append(sum(ref() is not None for ref in results)))
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames] == [
        "1", "2", "C", "1", "2", "D", "s", "Z",
        "2", "E", "Z",
        "D", "s", "3", "2", "D", "s", "D", "D", "C", "Z",
        "1", "2", "C", "Z",
        "2", "2", "D", "s", "E", "Z",
    ]
    errors = [body for kind, body in frames if kind == "E"]
    assert all(b"C54000\x00" in body for body in errors)
    assert [body for kind, body in frames if kind == "D"][:2] == [
        b"\x00\x02\x00\x00\x00\x04EMEA\x00\x00\x00\x03500",
        b"\x00\x02\x00\x00\x00\x02NA\x00\x00\x00\x03300",
    ]
    # Results still referenced anywhere, read before each frontend message:
    # a refused result is never kept, and a closed, finished or
    # transaction-ended cursor's rows are freed before the next message.
    assert alive == [0] * 6 + [1] * 6 + [0, 0, 1] + [0] * 8 + [1, 1, 0]


@pytest.mark.asyncio
async def test_catalogue_describe_reads_no_rows_and_reports_a_stop(monkeypatch):
    """A catalogue statement, prepared or bound, is described from its
    columns without reading its rows; it runs once, at Execute, where its
    result limits apply. A statement stopped at Describe, or at a Bind that
    needs its shape for per-column formats, fails with 57014 (never NoData or
    0A000), and the connection recovers at Sync."""
    import src.jdbc.server as srv
    from src.jdbc.catalogue import CatalogueDB

    calls = []
    server = _make_server(monkeypatch, calls, ["region"], [])
    server._catalogue = CatalogueDB(model_names=[], table_columns={})

    async def current(*_args, **_kwargs):
        return True

    monkeypatch.setattr(server, "_refresh_catalogue_if_stale", current)
    runs = []
    run = server._catalogue._run
    monkeypatch.setattr(
        server._catalogue, "_run", lambda *a, **k: runs.append(a) or run(*a, **k))
    # The first two statements are admitted already past their deadline.
    timeouts = iter([-1, -1])
    monkeypatch.setattr(srv, "system_snapshot_get", lambda _key: next(timeouts, 10))
    monkeypatch.setattr(srv, "_portal_row_buffer_cap", lambda: 2)
    parameterised = "SELECT count(*) FROM information_schema.tables WHERE table_name = $1"
    unnamed_execute = ("E", b"\x00" + struct.pack("!I", 0))
    try:
        writer = await _run_loop(server, [
            ("P", _parse_payload(parameterised, param_oids=(25,))),
            ("D", b"S\x00"),
            ("S", b""),
            ("P", _parse_payload("SELECT oid, typname FROM pg_catalog.pg_type")),
            ("B", _bind_payload([], result_formats=(0, 0))),
            ("S", b""),
            ("P", _parse_payload(parameterised, param_oids=(25,))),
            ("D", b"S\x00"),
            ("S", b""),
            # Over the row cap: described, then refused when it runs.
            ("P", _parse_payload("SELECT oid, typname FROM pg_catalog.pg_type")),
            ("B", _bind_payload([])),
            ("D", b"P\x00"),
            unnamed_execute,
            ("S", b""),
            ("P", _parse_payload(
                "SELECT oid, typname FROM pg_catalog.pg_type LIMIT 1")),
            ("B", _bind_payload([])),
            ("D", b"P\x00"),
            unnamed_execute,
            ("S", b""),
        ])
    finally:
        server._catalogue.close()
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames] == [
        "1", "E", "Z",
        "1", "E", "Z",
        "1", "t", "T", "Z",
        "1", "2", "T", "E", "Z",
        "1", "2", "T", "D", "C", "Z",
    ]
    errors = [body for kind, body in frames if kind == "E"]
    assert [b"C57014\x00" in body for body in errors] == [True, True, False]
    assert b"C54000\x00" in errors[2]
    descriptions = [body for kind, body in frames if kind == "T"]
    assert [struct.unpack("!H", body[:2])[0] for body in descriptions] == [1, 2, 2]
    # Described from columns: the only rows read are the two Executes'.
    assert len(runs) == 2 and calls == []


@pytest.mark.asyncio
async def test_catalogue_portal_describe_loads_no_relation_columns(monkeypatch):
    """A bound catalogue portal is described without loading the governed
    relation columns its rows need; Execute loads them, refuses (57014, no
    rows) while they are unavailable, and returns the rows once they load."""
    from src import router_client

    calls, builds = [], []
    server = _make_server(monkeypatch, calls, ["region"], [])
    columns = server._table_columns.pop("modelx")

    async def build():
        builds.append(1)
        if len(builds) == 1:
            raise RuntimeError("field surface unavailable")
        return columns

    server._lazy_catalogue = True
    server._model_names = ["modelx"]
    server._deferred_columns = {"modelx": router_client.DeferredRelationColumns("modelx", build)}
    server._catalogue = server._new_catalogue(False)

    async def current(*_args, **_kwargs):
        return True

    monkeypatch.setattr(server, "_refresh_catalogue_if_stale", current)
    seen = []
    listing = [
        ("P", _parse_payload("SELECT attname FROM pg_catalog.pg_attribute")),
        ("B", _bind_payload([])),
        ("D", b"P\x00"),
        ("E", b"\x00" + struct.pack("!I", 0)),
        ("S", b""),
    ]
    try:
        writer = await _run_loop(server, listing + listing, on_read=lambda: seen.append(len(builds)))
    finally:
        server._catalogue.close()
    frames = _backend_frames(writer.payload)
    kinds = [kind for kind, _ in frames]
    assert kinds[:5] == ["1", "2", "T", "E", "Z"]
    assert b"C57014\x00" in frames[3][1]
    assert kinds[5:8] == ["1", "2", "T"] and kinds[-2:] == ["C", "Z"]
    assert set(kinds[8:-2]) == {"D"}
    assert any(b"region" in body for kind, body in frames[8:-2])
    # Builds made before each frontend message: none by either Describe.
    assert seen == [0, 0, 0, 0, 1, 1, 1, 1, 1, 2, 2]
    assert calls == []


@pytest.mark.asyncio
async def test_portal_outside_a_transaction_ends_at_sync(monkeypatch):
    """Without BEGIN, Sync ends the implicit transaction and its portals."""
    calls = []
    server = _make_server(monkeypatch, calls, columns=["region", "revenue"],
                          rows=[["EMEA", "500"], ["NA", "300"], ["LATAM", "100"]])
    fetch_page = ("E", b"C_1\x00" + struct.pack("!I", 2))
    writer = await _run_loop(server, [
        ("P", _parse_payload("SELECT region, revenue FROM modelx", "S_1")),
        ("B", _bind_payload([], portal="C_1", stmt="S_1")),
        fetch_page,
        ("S", b""),
        fetch_page,
        ("S", b""),
    ])
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames] == ["1", "2", "D", "D", "s", "Z", "E", "Z"]
    assert [body for kind, body in frames if kind == "Z"] == [b"I", b"I"]
    assert b"C34000\x00" in next(body for kind, body in frames if kind == "E")


@pytest.mark.asyncio
async def test_bind_before_describe_executes_once(monkeypatch):
    """psycopg2/pgJDBC flow: Parse → Bind → Describe(portal) → Execute.

    The real query must run exactly once (at Describe) and Execute reuses rows.
    """
    calls: list = []
    server = _make_server(
        monkeypatch, calls,
        columns=["region", "revenue"],
        rows=[["EMEA", "800"]],
    )
    frames = [
        ("P", _parse_payload("SELECT region, revenue FROM modelx WHERE region = $1")),
        ("B", _bind_payload(["EMEA"])),
        ("D", b"P"),  # describe portal
        ("E", b"\x00\x00\x00\x00\x00"),  # execute (portal name + max rows)
        ("S", b""),
    ]
    writer = await _run_loop(server, frames)

    assert len(calls) == 1, f"expected exactly one execution, got {len(calls)}: {calls}"
    # The single executed SQL had the real bound value, not NULL.
    assert "EMEA" in calls[0]
    assert "NULL" not in calls[0]


@pytest.mark.asyncio
async def test_statement_describe_before_bind_does_not_probe(monkeypatch):
    """Parse → Describe(statement) → Bind → Execute.

    The pre-Bind Describe must NOT execute a NULL probe; only Execute runs.
    """
    calls: list = []
    server = _make_server(
        monkeypatch, calls,
        columns=["region", "revenue"],
        rows=[["EMEA", "800"]],
    )
    frames = [
        ("P", _parse_payload("SELECT region, revenue FROM modelx WHERE region = $1")),
        ("D", b"S"),  # describe statement (before bind)
        ("B", _bind_payload(["EMEA"])),
        ("E", b"\x00\x00\x00\x00\x00"),
        ("S", b""),
    ]
    writer = await _run_loop(server, frames)

    assert len(calls) == 1, f"expected exactly one execution, got {len(calls)}: {calls}"
    assert "EMEA" in calls[0]
    assert "NULL" not in calls[0]
    # A ParameterDescription was sent for the statement describe.
    assert b"t" in writer.payload[:1] or b"t" in writer.payload  # ParameterDescription type 't'


@pytest.mark.asyncio
async def test_describe_statement_emits_typed_metadata_without_execution(monkeypatch):
    """Statement describe of a simple projection types columns from catalogue."""
    calls: list = []
    server = _make_server(
        monkeypatch, calls,
        columns=["region", "revenue"],
        rows=[["EMEA", "800"]],
    )
    derived = server._describe_columns_metadata_only(
        "SELECT region, revenue FROM modelx WHERE region = $1"
    )
    assert derived is not None
    by_name = dict(derived)
    assert by_name["region"] == proto.OID_TEXT
    assert by_name["revenue"] == proto.OID_NUMERIC
    assert calls == []  # no execution


@pytest.mark.asyncio
async def test_describe_metadata_only_expands_star_and_still_declines_a_join(
    monkeypatch,
):
    """Bug-9433: ``SELECT *`` describes from the catalogue; a JOIN still declines.

    ``SELECT *`` previously returned ``None``, so the Describe branch answered
    NoData — a protocol lie for a SELECT. A prepared-statement client records
    that as "zero result columns" and then fails with
    ``ProtocolError: the number of columns in the result row (N) is different
    from what was described (0)``. The star shape IS derivable (it is the
    relation's catalogue column list, the same list ``_column_type_map`` types
    the executed result from), so it is derived.

    The multi-relation JOIN case is unchanged and still declines: its projection
    cannot be typed from one relation's catalogue, so the executed result stays
    authoritative.
    """
    calls: list = []
    server = _make_server(monkeypatch, calls, columns=["region"], rows=[])

    star = server._describe_columns_metadata_only("SELECT * FROM modelx WHERE x=$1")
    assert star is not None, "SELECT * must not be described as NoData"
    assert [name for name, _oid in star] == [
        col["name"] for col in server._table_columns["modelx"]
    ]
    assert calls == [], "describing must not execute the query"

    assert server._describe_columns_metadata_only(
        "SELECT a.region FROM modelx a JOIN other b ON true WHERE region=$1"
    ) is None


# ---------------------------------------------------------------------------
# F-001-02 — typed result columns
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_simple_query_columns_carry_real_oids(monkeypatch):
    calls: list = []
    server = _make_server(
        monkeypatch, calls,
        columns=["region", "revenue", "txn_count", "business_date"],
        rows=[["EMEA", "800.50", "12", "2024-01-01"]],
    )
    writer = _FakeWriter()
    await server._handle_user_query("SELECT region, revenue, txn_count, business_date FROM modelx", writer)

    # RowDescription frame ('T') must include the numeric/int/date OIDs, not text for all.
    payload = writer.payload
    assert struct.pack("!I", proto.OID_NUMERIC) in payload
    assert struct.pack("!I", proto.OID_INT8) in payload
    assert struct.pack("!I", proto.OID_DATE) in payload


@pytest.mark.asyncio
@pytest.mark.parametrize(("data_type", "oid", "values", "expected"), [
    ("boolean", proto.OID_BOOL, [True, False, "YES", "off"], ["t", "f", "t", "f"]),
    ("bytea", proto.OID_BYTEA, ["0080ff", ""], [r"\x0080ff", r"\x"]),
])
async def test_simple_query_emits_postgres_scalar_text(monkeypatch, data_type, oid, values, expected):
    server = _make_server(
        monkeypatch, [], columns=["result"],
        rows=[[value] for value in values] + [[None]],
    )
    server._table_columns["modelx"].append({"name": "result", "data_type": data_type})
    writer = _FakeWriter()

    await server._handle_user_query("SELECT result FROM modelx", writer)

    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames] == ["T"] + ["D"] * (len(values) + 1) + ["C", "Z"]
    assert _row_description_oids(frames[0][1]) == [oid]
    assert [_decode_text_data_row(body) for _, body in frames[1:-3]] == expected
    assert struct.unpack("!Hi", frames[-3][1]) == (1, -1)


@pytest.mark.asyncio
async def test_simple_query_encoding_failure_returns_protocol_error(monkeypatch):
    server = _make_server(
        monkeypatch, [], columns=["region"],
        rows=[["EMEA"], ["\ud800"]],
    )
    writer = _FakeWriter()
    await server._handle_user_query("SELECT region FROM modelx", writer)
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _body in frames] == ["E", "Z"]
    assert b"22P03" in frames[0][1]


@pytest.mark.asyncio
async def test_simple_query_value_normalisation_uses_catalogue_type_context(monkeypatch):
    """Bug-6054: row values are protected at the JDBC wire boundary.

    The gateway must derive numeric context from `_table_columns`, not from
    value shape. Text codes keep leading zeros, bigint strings keep exact
    precision, and numeric aggregate strings are normalised losslessly.
    """
    calls: list = []
    server = PGWireServer()
    server._jwt_token = "token"
    server._tenant_slug = "tenant"
    server._table_model_id = {"modelx": "m1"}
    server._table_include_hidden = {"modelx": False}
    server._table_persona_id = {"modelx": None}
    server._table_query_name = {}
    server._table_columns = {
        "modelx": [
            {"name": "code", "data_type": "text", "kind": "dimension"},
            {"name": "big_id", "data_type": "bigint", "kind": "dimension"},
            {"name": "count_value", "data_type": "numeric", "kind": "measure"},
        ],
    }

    async def fake_execute(*_args, **kwargs):
        calls.append(kwargs)
        return {
            "columns": ["code", "big_id", "count_value"],
            "rows": [{
                "code": "0042",
                "big_id": "9007199254740993",
                "count_value": "1.0E+5",
            }],
        }

    monkeypatch.setattr("src.jdbc.server.execute_query", fake_execute)

    writer = _FakeWriter()
    await server._handle_user_query(
        "SELECT code, big_id, count_value FROM modelx",
        writer,
    )

    assert len(calls) == 1
    payload = writer.payload
    assert b"0042" in payload
    assert b"9007199254740993" in payload
    assert b"100000" in payload
    assert b"1.0E+5" not in payload
    assert b"9007199254740992" not in payload


def test_type_columns_from_catalogue_promotes_names():
    server = PGWireServer()
    server._table_columns = {
        "modelx": [
            {"name": "revenue", "data_type": "numeric"},
            {"name": "region", "data_type": "text"},
        ]
    }
    typed = server._type_columns_from_catalogue(
        "SELECT revenue, region, computed_alias FROM modelx",
        ["revenue", "region", "computed_alias"],
    )
    assert typed[0] == {"name": "revenue", "type": "numeric"}
    assert typed[1] == {"name": "region", "type": "text"}
    # Unknown computed column falls back to text.
    assert typed[2] == {"name": "computed_alias", "type": "text"}


def test_map_type_oid_covers_date_and_int4():
    assert _map_type_oid("date") == proto.OID_DATE
    assert _map_type_oid("integer") == proto.OID_INT4
    assert _map_type_oid("bigint") == proto.OID_INT8
    assert _map_type_oid("int8") == proto.OID_INT8
    assert _map_type_oid("timestamp") == proto.OID_TIMESTAMP
    assert _map_type_oid("unknown_thing") == proto.OID_TEXT


# ---------------------------------------------------------------------------
# Bug-6055 / F-001-18 - extended-protocol $KPIs shaping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extended_protocol_raw_kpis_where_is_shaped(monkeypatch):
    """Parse -> Bind -> Describe -> Execute must apply the $KPIs shaper.

    Standard JDBC clients use the extended protocol. A projected $KPIs query is
    classified as raw, but the router returns all KPI rows and columns by
    contract; the gateway must still apply projection and WHERE before emitting
    DataRows.
    """
    calls: list = []
    server = PGWireServer()
    server._jwt_token = "token"
    server._tenant_slug = "tenant"
    server._table_model_id = {"modelx$KPIs": "m1"}
    server._table_include_hidden = {"modelx$KPIs": False}
    server._table_persona_id = {"modelx$KPIs": None}
    server._table_query_name = {}
    server._table_columns = {
        "modelx$KPIs": [
            {"name": "kpi_name", "data_type": "text", "kind": "dimension"},
            {"name": "value", "data_type": "numeric", "kind": "measure"},
            {"name": "status", "data_type": "integer", "kind": "dimension"},
            {"name": "goal", "data_type": "numeric", "kind": "measure"},
        ],
    }

    async def fake_execute(*_args, **kwargs):
        from shared.semantic.kpi_rowset import evaluate_kpi_query
        calls.append(kwargs)
        columns, rows, error = evaluate_kpi_query(kwargs["sql"], ["kpi_name", "value", "status", "goal"], [
            {"kpi_name": "On Target", "value": "1.0E+5", "status": 1, "goal": 90000},
            {"kpi_name": "Needs Attention", "value": "42.0", "status": 0, "goal": 100},
        ])
        assert error is None
        return {"columns": columns, "rows": rows}

    monkeypatch.setattr("src.jdbc.server.execute_query", fake_execute)

    sql = 'SELECT kpi_name, value FROM "modelx$KPIs" WHERE status = 0'
    frames = [
        ("P", _parse_payload(sql)),
        ("B", _bind_payload([])),
        ("D", b"P"),
        ("E", b"\x00\x00\x00\x00\x00"),
        ("S", b""),
    ]
    writer = await _run_loop(server, frames)

    assert len(calls) == 1
    assert calls[0].get("force_route") is None
    payload = writer.payload
    assert b"Needs Attention" in payload
    assert b"On Target" not in payload
    assert b"goal" not in payload
    assert b"status" not in payload
    assert b"SELECT 1" in payload


_KPI_COMPUTED_TYPE_CASES = [
    ('SELECT COUNT(*) AS n FROM "modelx$KPIs"', proto.OID_INT8, 2),
    ("SELECT CAST('3000000000' AS BIGINT) AS n FROM \"modelx$KPIs\" LIMIT 1", proto.OID_INT8, 3000000000),
    ('SELECT SUM(status) AS n FROM "modelx$KPIs"', proto.OID_INT8, 3),
    ('SELECT status + 1 AS n FROM "modelx$KPIs" ORDER BY status LIMIT 1', proto.OID_INT4, 2),
    ('SELECT CAST(status AS SMALLINT) AS n FROM "modelx$KPIs" ORDER BY status LIMIT 1', proto.OID_INT2, 1),
    ('SELECT CAST(16777217 AS REAL) AS n FROM "modelx$KPIs" LIMIT 1', proto.OID_FLOAT4, 16777216.0),
    ('SELECT CAST(16777217 AS REAL) + CAST(1 AS REAL) AS n FROM "modelx$KPIs" LIMIT 1', proto.OID_FLOAT4, 16777216.0),
    ('SELECT CAST(16777217 AS REAL) + 1 AS n FROM "modelx$KPIs" LIMIT 1', proto.OID_FLOAT8, 16777217.0),
    ('SELECT SUM(CAST(16777217 AS REAL) + CAST(1 AS REAL)) AS n FROM "modelx$KPIs"', proto.OID_FLOAT4, 33554432.0),
    ("SELECT CAST(status AS TEXT) AS n FROM \"modelx$KPIs\" WHERE CAST(status AS TEXT) LIKE '1%'", proto.OID_TEXT, "1"),
    ('SELECT value + 1 AS n FROM "modelx$KPIs" ORDER BY status LIMIT 1', proto.OID_NUMERIC, 2.5),
    ('SELECT CASE t.kpi_name WHEN 1.5 THEN 1 ELSE 0 END AS n '
     'FROM (SELECT value AS kpi_name FROM "modelx$KPIs") t ORDER BY t.kpi_name LIMIT 1',
     proto.OID_INT4, 1),
    ('SELECT CASE 1.5 WHEN t.kpi_name THEN 1 ELSE 0 END AS n '
     'FROM (SELECT value AS kpi_name FROM "modelx$KPIs") t ORDER BY t.kpi_name LIMIT 1',
     proto.OID_INT4, 1),
]


def _kpi_type_server(monkeypatch, calls):
    server = PGWireServer()
    server._jwt_token = "test-token"
    server._tenant_slug = "tenant"
    server._table_model_id = {"modelx$KPIs": "model-id"}
    server._table_include_hidden = {"modelx$KPIs": False}
    server._table_persona_id = {"modelx$KPIs": None}
    server._table_query_name = {}
    server._table_columns = {
        "modelx$KPIs": [
            {"name": "kpi_name", "data_type": "text", "kind": "dimension"},
            {"name": "status", "data_type": "integer", "kind": "dimension"},
            {"name": "value", "data_type": "numeric", "kind": "measure"},
        ],
    }

    async def _revalidate():
        return None

    async def _execute(**kwargs):
        from shared.semantic.kpi_rowset import evaluate_kpi_query, kpi_query_error_sqlstate
        from src.router_client import QueryRouterError

        calls.append(kwargs)
        columns, rows, error = evaluate_kpi_query(kwargs["sql"], ["kpi_name", "status", "value"], [
            {"kpi_name": "A", "status": 1, "value": "1.50"},
            {"kpi_name": "B", "status": 2, "value": "2.25"},
        ])
        if error:
            raise QueryRouterError(error, 422, sqlstate=kpi_query_error_sqlstate(error))
        return {"columns": columns, "rows": rows}

    monkeypatch.setattr(server, "_revalidate_session", _revalidate)
    monkeypatch.setattr("src.jdbc.server.execute_query", _execute)
    return server


def _jdbc_backend_frames(payload):
    frames = []
    while payload:
        size = struct.unpack("!I", payload[1:5])[0]
        frames.append((chr(payload[0]), payload[5:1 + size]))
        payload = payload[1 + size:]
    return frames


def _row_description_oids(body):
    count = struct.unpack("!H", body[:2])[0]
    offset = 2
    oids = []
    for _ in range(count):
        end = body.index(b"\x00", offset)
        offset = end + 1 + 4 + 2
        oids.append(struct.unpack("!I", body[offset:offset + 4])[0])
        offset += 4 + 2 + 4 + 2
    return oids


def _decode_integer_data_row(body, oid):
    assert struct.unpack("!H", body[:2])[0] == 1
    length = struct.unpack("!i", body[2:6])[0]
    raw = body[6:6 + length]
    fmt = {proto.OID_INT2: "!h", proto.OID_INT4: "!i", proto.OID_INT8: "!q"}[oid]
    return struct.unpack(fmt, raw)[0]


def _decode_float_data_row(body, oid):
    assert struct.unpack("!H", body[:2])[0] == 1
    length = struct.unpack("!i", body[2:6])[0]
    raw = body[6:6 + length]
    return struct.unpack("!f" if oid == proto.OID_FLOAT4 else "!d", raw)[0]


def _decode_text_data_row(body):
    assert struct.unpack("!H", body[:2])[0] == 1
    length = struct.unpack("!i", body[2:6])[0]
    return body[6:6 + length].decode("ascii")


def _decode_numeric_data_row(body):
    from decimal import Decimal, localcontext

    assert struct.unpack("!H", body[:2])[0] == 1
    length = struct.unpack("!i", body[2:6])[0]
    raw = body[6:6 + length]
    count, weight, sign, scale = struct.unpack("!hhHh", raw[:8])
    groups = [struct.unpack("!h", raw[8 + i * 2:10 + i * 2])[0] for i in range(count)]
    with localcontext() as context:
        context.prec = max(28, 4 * (count + max(weight, 0) + 2) + scale)
        value = sum(Decimal(group) * (Decimal(10000) ** (weight - i)) for i, group in enumerate(groups))
        return -value if sign == 0x4000 else value


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,param,expected", [
    ("SELECT $1 AS n", "12345678901234567890.123456789", "12345678901234567890.123456789"),
    ("SELECT $1 * 3", "0.1", "0.3"),
    ("SELECT 0.1 * 3", None, "0.3"),
])
@pytest.mark.parametrize("result_format", [0, 1])
async def test_tableless_numeric_is_exact_on_the_jdbc_wire(sql, param, expected, result_format):
    """Bug-13256: bound and literal NUMERIC arithmetic keeps PostgreSQL digits."""
    from decimal import Decimal
    from src.jdbc.catalogue import CatalogueDB

    server = PGWireServer()
    server._catalogue = CatalogueDB([], {})
    try:
        backend = _backend_frames((await _run_loop(server, [
            ("P", _parse_payload(sql, param_oids=[proto.OID_NUMERIC] if param else [])),
            ("B", _bind_payload([param] if param else [], result_formats=[result_format])),
            ("D", b"P\x00"),
            ("E", b"\x00" + struct.pack("!I", 0)),
            ("S", b""),
        ])).payload)
        descriptions = [body for kind, body in backend if kind == "T"]
        assert descriptions and all(_row_description_oids(body) == [proto.OID_NUMERIC] for body in descriptions)
        row = next(body for kind, body in backend if kind == "D")
        if result_format == 0:
            assert _decode_text_data_row(row) == expected
        else:
            assert _decode_numeric_data_row(row) == Decimal(expected)
            assert struct.unpack("!h", row[12:14])[0] == len(expected.partition(".")[2])
    finally:
        server._catalogue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("result_format", [0, 1])
@pytest.mark.parametrize("expression,source_value,oid,expected_text", [
    ("CURRENT_TIME", "09:05:22.606225Z", proto.OID_TIMETZ, "09:05:22.606225+00:00"),
    ("LOCALTIME", "09:05:22.606225", proto.OID_TIME, "09:05:22.606225"),
])
async def test_model_time_projection_has_postgres_type_and_wire_value(
    monkeypatch, expression, source_value, oid, expected_text, result_format,
):
    """Bug-13378: type a governed model expression before its TIMETZ wire encoding."""
    calls = []
    server = _make_server(monkeypatch, calls, ["ran_at"], [[source_value]])
    sql = f"SELECT {expression} AS ran_at FROM modelx"
    backend = _backend_frames((await _run_loop(server, [
        ("P", _parse_payload(sql)),
        ("B", _bind_payload([], result_formats=[result_format])),
        ("D", b"P\x00"),
        ("E", b"\x00" + struct.pack("!I", 0)),
        ("S", b""),
    ])).payload)
    assert [kind for kind, _ in backend] == ["1", "2", "T", "D", "C", "Z"]
    assert _row_description_oids(backend[2][1]) == [oid]
    row = backend[3][1]
    if result_format == 0:
        assert _decode_text_data_row(row) == expected_text
    else:
        length = struct.unpack("!i", row[2:6])[0]
        value = row[6:6 + length]
        micros = (9 * 3600 + 5 * 60 + 22) * 1_000_000 + 606225
        if oid == proto.OID_TIMETZ:
            assert length == 12
            assert struct.unpack("!qi", value) == (micros, 0)
        else:
            assert length == 8
            assert struct.unpack("!q", value) == (micros,)
    assert calls == [sql]


@pytest.mark.asyncio
@pytest.mark.parametrize("result_format", [0, 1])
async def test_tableless_current_time_has_postgres_type_and_fractional_wire_value(
    monkeypatch, result_format,
):
    """Bug-13378: tableless CURRENT_TIME keeps its fraction and zone in both formats."""
    from src.jdbc.catalogue import CatalogueDB

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = datetime(2026, 11, 10, 9, 5, 22, 606225, tzinfo=timezone.utc)
            return fixed.astimezone(tz) if tz is not None else fixed.replace(tzinfo=None)

    monkeypatch.setattr("src.jdbc.catalogue.datetime", FixedClock)
    server = PGWireServer()
    server._catalogue = CatalogueDB([], {})
    try:
        backend = _backend_frames((await _run_loop(server, [
            ("P", _parse_payload("SELECT CURRENT_TIME AS t")),
            ("B", _bind_payload([], result_formats=[result_format])),
            ("D", b"P\x00"),
            ("E", b"\x00" + struct.pack("!I", 0)),
            ("S", b""),
        ])).payload)
        assert [kind for kind, _ in backend] == ["1", "2", "T", "D", "C", "Z"]
        assert _row_description_oids(backend[2][1]) == [proto.OID_TIMETZ]
        row = backend[3][1]
        if result_format == 0:
            assert _decode_text_data_row(row) == "09:05:22.606225+00:00"
        else:
            length = struct.unpack("!i", row[2:6])[0]
            assert length == 12
            assert struct.unpack("!qi", row[6:6 + length]) == (
                (9 * 3600 + 5 * 60 + 22) * 1_000_000 + 606225, 0,
            )
    finally:
        server._catalogue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,sqlstate,message", [
    ("SELECT 1.0 / 0", b"22012", b"division by zero"),
    ("SELECT 1 / 0", b"22012", b"division by zero"),
    ("SELECT 1e131072", b"22003", b"value overflows numeric format"),
    ("SELECT (1e131072)", b"22003", b"value overflows numeric format"),
    ("SELECT -0e-16384", b"22003", b"value overflows numeric format"),
    ("SELECT 1e25, 1e25", b"54000", b"Constant SELECT result exceeds"),
])
@pytest.mark.parametrize("protocol", ["simple", "extended"])
async def test_tableless_numeric_failures_have_typed_errors_on_the_wire(sql, sqlstate, message, protocol, monkeypatch):
    """Bug-13256 and Bug-14185. Numeric errors and output bounds reach both protocols."""
    from src.jdbc.catalogue import CatalogueDB
    from src.jdbc import server as jdbc_server

    monkeypatch.setattr(jdbc_server.router_client, "_query_byte_ceiling", lambda: 60)
    server = PGWireServer()
    server._catalogue = CatalogueDB([], {})
    try:
        frames = [("Q", sql.encode() + b"\x00")] if protocol == "simple" else [
            ("P", _parse_payload(sql)),
            ("B", _bind_payload([])),
            ("E", b"\x00" + struct.pack("!I", 0)),
            ("S", b""),
        ]
        backend = _backend_frames((await _run_loop(server, frames)).payload)
        errors = [body for kind, body in backend if kind == "E"]
        assert len(errors) == 1
        assert b"C" + sqlstate + b"\x00" in errors[0]
        assert b"M" + message in errors[0]
        assert not any(kind == "D" for kind, _ in backend)
    finally:
        server._catalogue.close()


@pytest.mark.parametrize("sql,expected_oid,_expected_value", _KPI_COMPUTED_TYPE_CASES)
def test_kpi_computed_describe_uses_shared_types_without_execution(monkeypatch, sql, expected_oid, _expected_value):
    calls = []
    server = _kpi_type_server(monkeypatch, calls)
    described = server._describe_columns_metadata_only(sql)
    assert described == [("n", expected_oid)]
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,expected_oid,expected_value", _KPI_COMPUTED_TYPE_CASES)
async def test_simple_protocol_kpi_computed_oid_and_value(sql, expected_oid, expected_value, monkeypatch):
    calls = []
    server = _kpi_type_server(monkeypatch, calls)
    writer = _FakeWriter()
    await server._handle_user_query(sql, writer)
    frames = _jdbc_backend_frames(writer.payload)
    row_description = next(body for kind, body in frames if kind == "T")
    assert _row_description_oids(row_description) == [expected_oid]
    data_row = next(body for kind, body in frames if kind == "D")
    value = _decode_text_data_row(data_row)
    if expected_oid in (proto.OID_INT2, proto.OID_INT4, proto.OID_INT8):
        assert int(value) == expected_value
    elif expected_oid in (proto.OID_FLOAT4, proto.OID_FLOAT8):
        assert float(value) == expected_value
    elif expected_oid == proto.OID_TEXT:
        assert value == expected_value
    else:
        from decimal import Decimal
        assert Decimal(value) == Decimal(str(expected_value))
    assert len(calls) == 1
    # Bug-13230: both wire protocols forward the original statement to its owner.
    assert calls[0]["sql"] == sql


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,expected_oid,expected_value", _KPI_COMPUTED_TYPE_CASES)
async def test_extended_protocol_kpi_describe_execute_oid_and_binary_value(sql, expected_oid, expected_value, monkeypatch):
    calls = []
    server = _kpi_type_server(monkeypatch, calls)
    frames = [
        ("P", _parse_payload(sql)),
        ("D", b"S\x00"),
        ("B", _bind_payload([], result_formats=[1])),
        ("E", b"\x00\x00\x00\x00\x00"),
        ("S", b""),
    ]
    writer = await _run_loop(server, frames)
    backend = _jdbc_backend_frames(writer.payload)
    descriptions = [body for kind, body in backend if kind == "T"]
    assert descriptions and all(_row_description_oids(body) == [expected_oid] for body in descriptions)
    data_row = next(body for kind, body in backend if kind == "D")
    if expected_oid in (proto.OID_INT2, proto.OID_INT4, proto.OID_INT8):
        assert _decode_integer_data_row(data_row, expected_oid) == expected_value
    elif expected_oid in (proto.OID_FLOAT4, proto.OID_FLOAT8):
        assert _decode_float_data_row(data_row, expected_oid) == expected_value
    elif expected_oid == proto.OID_TEXT:
        length = struct.unpack("!i", data_row[2:6])[0]
        assert data_row[6:6 + length].decode("utf-8") == expected_value
    else:
        assert expected_oid == proto.OID_NUMERIC
        from decimal import Decimal
        assert _decode_numeric_data_row(data_row) == Decimal(str(expected_value))
    assert len(calls) == 1
    # Bug-13230: both wire protocols forward the original statement to its owner.
    assert calls[0]["sql"] == sql


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,expected_sqlstate", [
    ('SELECT status + TRUE FROM "modelx$KPIs"', "42601"),
    ('SELECT NULLIF(status, TRUE) FROM "modelx$KPIs"', "42601"),
    ('SELECT status FROM "modelx$KPIs" WHERE status', "42601"),
    ('SELECT status FROM "modelx$KPIs" WHERE status AND TRUE', "42601"),
    ("""SELECT status FROM "modelx$KPIs" WHERE CAST(status AS BIGINT) LIKE '1%'""", "42601"),
    ('SELECT LENGTH(status) FROM "modelx$KPIs"', "42601"),
    ('SELECT LOWER(status) FROM "modelx$KPIs"', "42601"),
    ('SELECT CAST(40000 AS SMALLINT) FROM "modelx$KPIs"', "22003"),
    ('SELECT CAST(2147483647 AS INTEGER) + 1 FROM "modelx$KPIs"', "22003"),
    ("SELECT CASE WHEN TRUE THEN status ELSE 'not_an_integer' END FROM \"modelx$KPIs\"", "42601"),
    ('SELECT CASE t.value WHEN 1.5 THEN 1 ELSE 0 END '
     'FROM (SELECT kpi_name AS value FROM "modelx$KPIs") t', "42601"),
    ('SELECT CASE 1.5 WHEN t.value THEN 1 ELSE 0 END '
     'FROM (SELECT kpi_name AS value FROM "modelx$KPIs") t', "42601"),
])
async def test_extended_protocol_kpi_type_errors_return_error_response(sql, expected_sqlstate, monkeypatch):
    calls = []
    server = _kpi_type_server(monkeypatch, calls)
    writer = await _run_loop(server, [
        ("P", _parse_payload(sql)),
        ("B", _bind_payload([])),
        ("E", b"\x00\x00\x00\x00\x00"),
        ("S", b""),
    ])
    frames = _jdbc_backend_frames(writer.payload)
    errors = [body for kind, body in frames if kind == "E"]
    assert len(errors) == 1
    assert f"C{expected_sqlstate}\x00".encode() in errors[0]
    assert not any(kind == "D" for kind, _ in frames)
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("extended", [False, True])
async def test_router_types_values_and_truncation_reach_the_wire(monkeypatch, extended):
    import json

    server = _make_server(monkeypatch, [], [], [])
    names = ["payload", "tags", "reading"]
    server._table_columns["modelx"] += [{"name": name, "data_type": "text"} for name in names]
    sql = "SELECT payload, tags, reading FROM modelx"

    async def answer(**kwargs):
        return {
            "columns": names,
            "column_types": {"payload": "jsonb", "tags": "text[]", "reading": "double precision"},
            "rows": [{"payload": {"admitted": True}, "tags": ["a,b", None, "NULL", ""], "reading": -0.0}],
            "route_type": "source", "reason": "fresh model data", "truncated": True, "row_limit": 1,
        }

    monkeypatch.setattr("src.jdbc.server.execute_query", answer)
    if extended:
        messages = [
            ("P", _parse_payload(sql)),
            ("B", _bind_payload([])),
            ("D", b"P\x00"),
            ("E", b"\x00" + struct.pack("!I", 0)),
            ("S", b""),
        ]
    else:
        messages = [("Q", sql.encode() + b"\x00")]
    writer = await _run_loop(server, messages)
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames if kind not in ("1", "2")] == [
        "T", "D", "N", "N", "C", "Z",
    ]
    fields = next(body for kind, body in frames if kind == "T")
    assert _row_description_oids(fields) == [3802, 1009, proto.OID_FLOAT8]
    row = next(body for kind, body in frames if kind == "D")
    values = []
    offset = 2
    for _ in names:
        size = struct.unpack_from("!i", row, offset)[0]
        values.append(row[offset + 4:offset + 4 + size].decode("utf-8"))
        offset += 4 + size
    assert json.loads(values[0]) == {"admitted": True}
    assert values[1:] == ['{"a,b",NULL,"NULL",""}', "-0"]
    route, warning = [body for kind, body in frames if kind == "N"]
    assert b"Query route: source. fresh model data\x00" in route
    assert b"SWARNING\x00C01000\x00" in warning
    assert b"1-row limit" in warning


@pytest.mark.asyncio
@pytest.mark.parametrize("describe_portal", [False, True])
async def test_binary_catalogue_varchar_preserves_type_and_value(monkeypatch, describe_portal):
    server = _make_server(monkeypatch, [], [], [])
    server._model_names = ["modelx"]
    server._catalogue = server._new_catalogue(False)
    server._catalogue_built_at = time.monotonic()
    sql = (
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_name = 'modelx' AND column_name = 'region'"
    )
    messages = [
        ("P", _parse_payload(sql)),
        ("D", b"S\x00"),
        ("B", _bind_payload([], result_formats=[1])),
    ]
    if describe_portal:
        messages.append(("D", b"P\x00"))
    try:
        writer = await _run_loop(server, messages + [("E", b"\x00" * 5), ("S", b"")])
    finally:
        server._catalogue.close()

    frames = _backend_frames(writer.payload)
    assert not [body for kind, body in frames if kind == "E"]
    descriptions = [body for kind, body in frames if kind == "T"]
    assert len(descriptions) == (2 if describe_portal else 1)
    assert all(_row_description_oids(body) == [1043] for body in descriptions)
    if describe_portal:
        assert struct.unpack("!H", descriptions[-1][-2:])[0] == 1
    assert [_decode_text_data_row(body) for kind, body in frames if kind == "D"] == ["text"]
    assert [kind for kind, _ in frames[-2:]] == ["C", "Z"]


@pytest.mark.asyncio
async def test_binary_json_and_array_result_request_is_refused_and_text_query_recovers(monkeypatch):
    import json

    server = _make_server(monkeypatch, [], [], [])
    server._table_columns["modelx"] += [
        {"name": "payload", "data_type": "jsonb"},
        {"name": "tags", "data_type": "text[]"},
    ]
    sql = "SELECT payload, tags FROM modelx"

    async def answer(**kwargs):
        return {
            "columns": ["payload", "tags"],
            "column_types": {"payload": "jsonb", "tags": "text[]"},
            "rows": [{"payload": {"admitted": True}, "tags": ["a,b", None, "NULL", ""]}],
        }

    monkeypatch.setattr("src.jdbc.server.execute_query", answer)
    writer = await _run_loop(server, [
        ("P", _parse_payload(sql)),
        ("D", b"S\x00"),
        ("B", _bind_payload([], result_formats=[1, 1])),
        ("E", b"\x00" + struct.pack("!I", 0)),
        ("S", b""),
        ("P", _parse_payload(sql)),
        ("B", _bind_payload([], result_formats=[0, 0])),
        ("E", b"\x00" + struct.pack("!I", 0)),
        ("S", b""),
    ])
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames] == [
        "1", "t", "T", "2", "E", "Z", "1", "2", "D", "C", "Z",
    ]
    assert _row_description_oids(frames[2][1]) == [3802, 1009]
    assert b"C0A000\x00" in frames[4][1]
    row = frames[8][1]
    assert struct.unpack("!H", row[:2])[0] == 2
    values = []
    offset = 2
    for _ in range(2):
        size = struct.unpack("!i", row[offset:offset + 4])[0]
        values.append(row[offset + 4:offset + 4 + size].decode("utf-8"))
        offset += 4 + size
    assert json.loads(values[0]) == {"admitted": True}
    assert values[1] == '{"a,b",NULL,"NULL",""}'


@pytest.mark.asyncio
@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("identifier", ["application_name", '"application_name"'])
async def test_session_settings_agree_across_show_and_catalogue_reads(monkeypatch, extended, identifier):
    import src.jdbc.server as jdbc_server

    monkeypatch.setattr(jdbc_server.settings, "GATEWAY_JDBC_SESSION_STATE_MAX_BYTES", 2048)
    # Extended Parse and Bind retain two copies of the SQL. Both fit, but
    # retaining the new setting as well must fail at Execute.
    oversized = "x" * (400 if extended else 1600)
    server = _make_server(monkeypatch, [], [], [])
    server._tls_active = True
    server._jdbc_port = 15433
    server._startup_application_name = server._application_name = "initial client"
    server._catalogue = server._new_catalogue(False)
    startup_size = server._session_state_size()

    async def current(*args, **kwargs):
        return True

    monkeypatch.setattr(server, "_refresh_catalogue_if_stale", current)
    reads = [
        f"SHOW {identifier}",
        "SELECT current_setting('application_name')",
        "SELECT setting FROM pg_settings WHERE name = 'application_name'",
    ]
    commands = [
        f"SET {identifier} TO 'report''s client'",
        *reads,
        f"SET application_name TO '{oversized}'",
        *reads,
        "SHOW ssl",
        "SHOW port",
        "SHOW transaction_read_only",
        "SHOW default_transaction_read_only",
        "SHOW timezone_abbreviations",
        "SELECT current_setting('timezone_abbreviations')",
        "SELECT setting FROM pg_settings WHERE name = 'timezone_abbreviations'",
        "SELECT rolsuper FROM pg_roles WHERE rolname = current_user",
        "SET statement_timeout TO '30s'",
        f"RESET {identifier}",
        *reads,
    ]
    messages = []
    for command in commands:
        if extended:
            messages.extend([
                ("P", _parse_payload(command)), ("B", _bind_payload([])),
                ("E", b"\x00" + struct.pack("!I", 0)), ("S", b""),
            ])
        else:
            messages.append(("Q", command.encode() + b"\x00"))
    if extended:
        # Release the unnamed statement and its portal before comparing retained settings.
        messages.extend([("C", b"S\x00"), ("S", b"")])
    try:
        writer = await _run_loop(server, messages)
        assert server._session_state_size() == startup_size
    finally:
        server._catalogue.close()
    frames = _backend_frames(writer.payload)
    assert [_decode_text_data_row(body) for kind, body in frames if kind == "D"] == [
        *(["report's client"] * 6),
        "on", "15433", "on", "on", "Default", "Default", "Default", "f",
        *(["initial client"] * 3),
    ]
    errors = [body for kind, body in frames if kind == "E"]
    assert len(errors) == 2
    assert b"C54000\x00" in errors[0]
    if extended:
        index = frames.index(("E", errors[0]))
        assert frames[index - 1][0] == "2"  # BindComplete
    assert b"C0A000\x00" in errors[1] and b"statement_timeout" in errors[1]
    assert [body for kind, body in frames if kind == "S"] == [
        b"application_name\x00report's client\x00", b"application_name\x00initial client\x00",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("describe", [b"S\x00", b"P\x00"], ids=["statement", "unbound-portal"])
@pytest.mark.parametrize(("sql", "sqlstate"), [
    ("SELECT oid FROM pg_catalog.pg_missing_relation WHERE oid = $1", "42P01"),
    ("SELECT missing_column FROM pg_catalog.pg_class WHERE oid = $1", "42703"),
    ("SELECT pg_missing_function(oid) FROM pg_catalog.pg_class WHERE oid = $1", "42883"),
], ids=["relation", "column", "function"])
async def test_parameterized_catalogue_describe_reports_missing_object(
    monkeypatch, sql, sqlstate, describe,
):
    """A catalogue object error does not depend on the bound value: Describe
    before Bind reports it, never NoData, and the next statement still runs.
    Bug-13673, Bug-18027."""
    from src.jdbc.catalogue import CatalogueDB

    server = _make_server(monkeypatch, [], [], [])
    server._catalogue = CatalogueDB([], {})
    server._catalogue_built_at = time.monotonic()
    valid = "SELECT relname FROM pg_catalog.pg_class WHERE oid = $1"
    try:
        writer = await _run_loop(server, [
            ("P", _parse_payload(sql, param_oids=(proto.OID_INT4,))),
            ("D", describe), ("S", b""),
            ("P", _parse_payload(valid, param_oids=(proto.OID_INT4,))),
            ("D", describe), ("S", b""),
        ])
    finally:
        server._catalogue.close()
    frames = _backend_frames(writer.payload)
    valid_describe = ["t", "T"] if describe == b"S\x00" else ["T"]
    assert [kind for kind, _ in frames] == ["1", "E", "Z", "1", *valid_describe, "Z"]
    assert f"C{sqlstate}\x00".encode() in frames[1][1]
    assert frames[-2][1][2:].split(b"\x00", 1)[0] == b"relname"


@pytest.mark.asyncio
async def test_fresh_catalogue_types_multiple_untyped_prepares_without_refetch(monkeypatch):
    from unittest.mock import AsyncMock

    server = _make_server(monkeypatch, [], [], [])
    server._lazy_catalogue = True
    server._catalogue_built_at = time.monotonic()
    server._catalogue = server._new_catalogue(False)
    fingerprint = AsyncMock(side_effect=AssertionError("fresh policy was re-read"))
    fetch = AsyncMock(side_effect=AssertionError("fresh catalogue was reloaded"))
    monkeypatch.setattr(server, "_persona_cls_fingerprint", fingerprint)
    monkeypatch.setattr("src.jdbc.server.fetch_model_metadata", fetch)
    monkeypatch.setattr("src.jdbc.server._catalogue_cls_ttl", lambda: 60)
    sql = "SELECT business_date FROM modelx WHERE business_date = $1"
    try:
        writer = await _run_loop(server, [
            frame
            for name in ("first", "second")
            for frame in (("P", _parse_payload(sql, name)),
                          ("D", b"S" + name.encode() + b"\x00"), ("S", b""))
        ])
    finally:
        server._catalogue.close()
    frames = _backend_frames(writer.payload)
    assert [body for kind, body in frames if kind == "t"] == [
        struct.pack("!HI", 1, proto.OID_DATE),
    ] * 2
    fingerprint.assert_not_awaited()
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_refuses_to_send_a_new_type_under_a_prepared_description(monkeypatch):
    server = _make_server(monkeypatch, [], [], [])

    async def answer(**kwargs):
        return {"columns": ["region"], "column_types": {"region": "integer"}, "rows": [[7]]}

    monkeypatch.setattr("src.jdbc.server.execute_query", answer)
    writer = await _run_loop(server, [
        ("P", _parse_payload("SELECT region FROM modelx", "saved")),
        ("D", b"Ssaved\x00"), ("S", b""),
        ("B", _bind_payload([], stmt="saved", result_formats=[1])),
        ("E", b"\x00" + struct.pack("!I", 0)), ("S", b""),
        ("Q", b"SELECT region FROM modelx\x00"),
    ])
    frames = _backend_frames(writer.payload)
    assert [kind for kind, _ in frames] == ["1", "t", "T", "Z", "2", "E", "Z", "T", "D", "C", "Z"]
    assert b"C0A000\x00" in frames[5][1]
    assert _row_description_oids(frames[7][1]) == [proto.OID_INT4]
    assert _decode_text_data_row(frames[8][1]) == "7"


@pytest.mark.asyncio
@pytest.mark.parametrize("extended", [False, True])
async def test_missing_relation_and_response_size_have_distinct_sqlstates(monkeypatch, extended):
    from src.router_client import QueryByteCeilingExceeded

    server = _make_server(monkeypatch, [], [], [])

    async def oversized(**kwargs):
        raise QueryByteCeilingExceeded(response_bytes=257, ceiling=256)

    monkeypatch.setattr("src.jdbc.server.execute_query", oversized)
    messages = []
    for sql in ("SELECT region FROM unavailable_model", "SELECT region FROM modelx"):
        if extended:
            messages.extend([
                ("P", _parse_payload(sql)), ("B", _bind_payload([])),
                ("E", b"\x00" + struct.pack("!I", 0)), ("S", b""),
            ])
        else:
            messages.append(("Q", sql.encode() + b"\x00"))
    writer = await _run_loop(server, messages)
    errors = [body for kind, body in _backend_frames(writer.payload) if kind == "E"]
    assert len(errors) == 2
    assert b"C42P01\x00" in errors[0]
    assert b"C54000\x00" in errors[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["simple", "extended"])
@pytest.mark.parametrize("truncated", [True, False])
async def test_router_truncation_reaches_jdbc_warning_channel(monkeypatch, protocol, truncated):
    server = _make_server(monkeypatch, [], ["region"], [["EMEA"], ["APAC"]])

    async def router_query(**_request):
        return {"columns": ["region"], "rows": [["EMEA"], ["APAC"]], "truncated": truncated}

    monkeypatch.setattr("src.jdbc.server.execute_query", router_query)
    sql = "SELECT region FROM modelx"
    if protocol == "simple":
        messages = [("Q", sql.encode() + b"\x00")]
    else:
        # Two Execute pages represent one router result and one warning.
        messages = [
            ("P", _parse_payload(sql)),
            ("B", _bind_payload([])),
            ("D", b"P\x00"),
            ("E", b"\x00" + struct.pack("!I", 1)),
            ("E", b"\x00" + struct.pack("!I", 1)),
            ("S", b""),
        ]
    writer = await _run_loop(server, messages + [("X", b"")])
    frames = _backend_frames(writer.payload)
    assert [payload for kind, payload in frames if kind == "D"] == [
        proto.data_row(["EMEA"])[5:], proto.data_row(["APAC"])[5:],
    ]
    assert all(kind != "E" for kind, _ in frames)
    notices = [payload for kind, payload in frames if kind == "N"]
    assert len(notices) == int(truncated)
    if notices:
        assert b"truncated" in notices[0]
