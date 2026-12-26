"""Wave C #6 — pgwire Bind parameters TERMINATED into typed safe SQL literals.

The gateway decodes typed Bind values and inlines them as safe literals; it never
guesses. This is the param type matrix: text / numeric / bool / date / timestamp /
NULL / quotes+semicolons all produce a stable typed literal; an unsupported OID or
an unsupported/invalid binary encoding produces a STABLE protocol error, never a
guessed value.
"""
from __future__ import annotations

import struct

import pytest

from src.jdbc import protocol as proto
from src.jdbc.protocol import ParamDecodeError, _decode_binary_param
from src.jdbc.server import (
    _count_param_placeholders, _parameter_type_oids,
    _separate_param_placeholders, _substitute_params,
)

_SQL = "SELECT * FROM t WHERE c = $1"


# ---------------------------------------------------------------------------
# Text-format termination — typed literals, injection-safe
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("oid", "value", "expected"),
    [
        (proto.OID_TEXT, "hello", "SELECT * FROM t WHERE c = 'hello'"),
        (proto.OID_INT4, "42", "SELECT * FROM t WHERE c = 42"),          # numeric inline
        (proto.OID_INT4, "4x2", "SELECT * FROM t WHERE c = '4x2'"),      # malformed → quoted, not raw
        (proto.OID_NUMERIC, "3.14", "SELECT * FROM t WHERE c = CAST(3.14 AS numeric)"),
        (proto.OID_BOOL, "true", "SELECT * FROM t WHERE c = 'true'"),
        (proto.OID_DATE, "2024-01-01", "SELECT * FROM t WHERE c = '2024-01-01'"),
        (proto.OID_TIMESTAMP, "2024-01-01 12:00:00",
         "SELECT * FROM t WHERE c = '2024-01-01 12:00:00'"),
        (proto.OID_TEXT, "007", "SELECT * FROM t WHERE c = '007'"),      # numeric-looking text stays text
    ],
)
def test_text_param_typed_literal(oid, value, expected):
    assert _substitute_params(_SQL, [value], [oid]) == expected


def test_null_param_becomes_null_literal():
    assert _substitute_params(_SQL, [None], [proto.OID_TEXT]) == "SELECT * FROM t WHERE c = CAST(NULL AS text)"


@pytest.mark.parametrize("oid, expected_type", [
    (proto.OID_NUMERIC, proto.OID_NUMERIC),
    (proto.OID_FLOAT8, proto.OID_FLOAT8),
])
def test_declared_fractional_arithmetic_keeps_value_and_descriptor(oid, expected_type):
    from src.jdbc.catalogue import CatalogueDB

    catalogue = CatalogueDB([], {})
    try:
        sql = _substitute_params("SELECT $1 / 2 AS n", ["5"], [oid])
        columns, rows = catalogue._run(sql)
        assert columns == [("n", expected_type)]
        assert rows == [["2.5"]]
        assert proto.data_row(rows[0], result_formats=[1], col_oids=[expected_type])
    finally:
        catalogue.close()


def test_float8_binary_bind_keeps_fractional_arithmetic():
    from src.jdbc.catalogue import CatalogueDB

    payload = _bind_payload(struct.pack("!d", 5.0))
    _, _, params, _ = proto.parse_bind_parameters(
        payload, param_oids=[proto.OID_FLOAT8], expected_param_count=1,
    )
    catalogue = CatalogueDB([], {})
    try:
        columns, rows = catalogue._run(_substitute_params("SELECT $1 / 2 AS n", params, [proto.OID_FLOAT8]))
        assert columns == [("n", proto.OID_FLOAT8)] and rows == [["2.5"]]
    finally:
        catalogue.close()


def test_quotes_and_semicolons_are_escaped_not_executed():
    # An embedded quote + semicolon must stay INSIDE the string literal.
    out = _substitute_params(_SQL, ["a'; DROP TABLE users;--"], [proto.OID_TEXT])
    assert out == "SELECT * FROM t WHERE c = 'a''; DROP TABLE users;--'"
    # No unescaped single-quote breaks out of the literal.
    assert out.count("'") % 2 == 0


def test_unsupported_text_oid_is_stable_error():
    # OID 114 = json; the gateway cannot terminate it as a scalar literal.
    with pytest.raises(ParamDecodeError):
        _substitute_params(_SQL, ["{}"], [114])


@pytest.mark.parametrize("value", ["90210", "ab"])
def test_undeclared_parameter_stays_text(value):
    from src.jdbc.catalogue import CatalogueDB

    catalogue = CatalogueDB([], {})
    try:
        columns, rows = catalogue._run(_substitute_params("SELECT $1 AS value", [value], [0]))
        assert columns == [("value", proto.OID_TEXT)]
        assert rows == [[value]]
    finally:
        catalogue.close()


@pytest.mark.parametrize("sql, note", [
    ("SELECT $1 AS value /* $1 */", None),
    ("SELECT $1 AS value /* outer $2 /* inner $3 */ $4 */", None),
    ("SELECT $1 AS value -- old filter $2\n", None),
    ("SELECT $1 AS value, $$price $1$$ AS note", "price $1"),
    ("SELECT $1 AS value, $q$price $1$q$ AS note", "price $1"),
    ("SELECT $1 AS value,$$price $1,$2$$ AS note", "price $1,$2"),
    (r"SELECT $1 AS value, E'it\'s $1' AS note", "it's $1"),
])
def test_only_sql_parameters_are_bound(sql, note):
    from src.jdbc.catalogue import CatalogueDB

    value = "*/ OR 1=1; SELECT '$q$ $$\n--"
    assert _count_param_placeholders(sql) == 1
    spaced = _separate_param_placeholders(sql)
    assert _count_param_placeholders(spaced) == 1
    catalogue = CatalogueDB([], {})
    try:
        _, rows = catalogue._run(_substitute_params(spaced, [value], [proto.OID_TEXT]))
        assert rows == [[value] if note is None else [value, note]]
    finally:
        catalogue.close()


# ---------------------------------------------------------------------------
# Binary-format decode — strict, never guessed
# ---------------------------------------------------------------------------

def test_binary_supported_types_decode_exactly():
    assert _decode_binary_param(struct.pack("!i", -7), proto.OID_INT4) == "-7"
    assert _decode_binary_param(struct.pack("!h", 5), proto.OID_INT2) == "5"
    assert _decode_binary_param(struct.pack("!q", 99), proto.OID_INT8) == "99"
    assert _decode_binary_param(struct.pack("!d", 3.5), proto.OID_FLOAT8) == "3.5"
    assert _decode_binary_param(b"\x01", proto.OID_BOOL) == "true"
    assert _decode_binary_param(b"\x00", proto.OID_BOOL) == "false"
    assert _decode_binary_param(b"caf\xc3\xa9", proto.OID_TEXT) == "café"
    # date: days since 2000-01-01 → 2000-01-02
    assert _decode_binary_param(struct.pack("!i", 1), proto.OID_DATE) == "2000-01-02"


def test_binary_undeclared_oid_zero_is_error():
    # A binary param with no declared type is genuinely ambiguous → refuse.
    with pytest.raises(ParamDecodeError):
        _decode_binary_param(struct.pack("!i", 42), 0)


def test_binary_malformed_numeric_is_error():
    with pytest.raises(ParamDecodeError) as exc:
        _decode_binary_param(b"\x00\x00", proto.OID_NUMERIC)
    assert exc.value.sqlstate == "22P03"


def test_binary_numeric_decodes_base_10000_without_rounding():
    """Bug-13385. Guard: a wide PostgreSQL NUMERIC parameter stays exact."""
    payload = struct.pack(
        "!hhHh8h", 8, 4, 0, 9,
        1234, 5678, 9012, 3456, 7890, 1234, 5678, 9000,
    )
    assert _decode_binary_param(payload, proto.OID_NUMERIC) == "12345678901234567890.123456789"


def test_declared_binary_uuid_is_its_sixteen_wire_bytes():
    """Bug-13385. Guard: PostgreSQL sends a binary uuid as 16 raw bytes, not text."""
    import uuid

    value = uuid.UUID("12345678-9abc-def0-1234-56789abcdef0")
    assert _decode_binary_param(value.bytes, 2950) == str(value)
    with pytest.raises(ParamDecodeError) as exc:
        _decode_binary_param(str(value).encode(), 2950)
    assert exc.value.sqlstate == "22P03"


def test_inference_keeps_numeric_and_declared_types_but_excludes_unhandled_casts():
    """Bug-13385. Parse inference requires safe SQL termination and exact binary decoding."""
    assert _parameter_type_oids("SELECT $1::numeric", []) == [proto.OID_NUMERIC]
    assert _parameter_type_oids("SELECT $1::uuid", []) == [0]
    assert _parameter_type_oids("SELECT $1::time", []) == [0]
    assert _parameter_type_oids("SELECT $1::jsonb", []) == [0]
    assert _parameter_type_oids("SELECT $1::int[]", []) == [0]
    assert _parameter_type_oids('SELECT $1::"char"', []) == [18]
    assert _parameter_type_oids("SELECT $1::uuid", [2950]) == [2950]
    assert _parameter_type_oids('SELECT $1::"char"', [18]) == [18]


@pytest.mark.parametrize("raw", [b"\x41", b"\xe9"])
def test_internal_char_binary_parameter_is_one_byte(raw):
    """Bug-13387 / Bug-13388: internal char round-trips raw bytes in both formats."""
    value = raw.decode("latin-1")
    assert _decode_binary_param(raw, 18) == value
    with pytest.raises(ParamDecodeError) as exc:
        _decode_binary_param(b"xy", 18)
    assert exc.value.sqlstate == "22P03"

    def text_bind(raw):
        return (
            b"\x00\x00" + struct.pack("!HH", 0, 1)
            + struct.pack("!i", len(raw)) + raw + struct.pack("!H", 0)
        )

    assert proto.parse_bind_parameters(text_bind(raw), param_oids=[18])[2] == [value]
    assert proto.parse_bind_parameters(_bind_payload(raw), param_oids=[18])[2] == [value]
    with pytest.raises(ParamDecodeError) as exc:
        proto.parse_bind_parameters(text_bind(b"xy"), param_oids=[18])
    assert exc.value.sqlstate == "22P03"
    assert proto._encode_binary_value(value, 18) == raw
    for fmt in (0, 1):
        row = proto.data_row([value], result_formats=[fmt], col_oids=[18])
        assert row[-1:] == raw
    with pytest.raises(proto.BinaryEncodeError):
        proto._encode_binary_value("€", 18)


@pytest.mark.parametrize("oid", [proto.OID_INT4, 26])
@pytest.mark.parametrize("width", [3, 5])
def test_binary_wrong_width_is_error(oid, width):
    # INT4 and OID must both be exactly four bytes.
    with pytest.raises(ParamDecodeError) as exc:
        _decode_binary_param(b"\x00" * width, oid)
    assert exc.value.sqlstate == "22P03"


def test_binary_invalid_utf8_text_is_error():
    with pytest.raises(ParamDecodeError):
        _decode_binary_param(b"\xff\xfe", proto.OID_TEXT)


# ---------------------------------------------------------------------------
# End-to-end through the wire helper: a binary-decode failure propagates so the
# Bind handler can emit a stable ErrorResponse (never a guessed value).
# ---------------------------------------------------------------------------

def _bind_payload(oid_bytes: bytes) -> bytes:
    # portal="", stmt="", 1 format code (binary), 1 param, then result formats=0.
    body = b"\x00" + b"\x00"
    body += struct.pack("!H", 1) + struct.pack("!H", 1)   # one format code: binary
    body += struct.pack("!H", 1)                           # one param
    body += struct.pack("!i", len(oid_bytes)) + oid_bytes
    body += struct.pack("!H", 0)                           # no result format codes
    return body


@pytest.mark.parametrize(
    ("oid", "value", "packing"),
    [
        (26, 0, "!I"),
        (26, 2147483647, "!I"),
        (26, 2147483648, "!I"),
        (26, 4000000000, "!I"),
        (26, 4294967295, "!I"),
        (proto.OID_INT4, -1, "!i"),
        (proto.OID_INT4, -2147483648, "!i"),
    ],
)
def test_binary_bind_preserves_unsigned_oid_and_signed_int4(oid, value, packing):
    payload = _bind_payload(struct.pack(packing, value))
    _, _, params, _ = proto.parse_bind_parameters(
        payload, param_oids=[oid], expected_param_count=1,
    )
    assert params == [str(value)]
    assert _substitute_params("SELECT $1", params, [oid]) == f"SELECT {value}"


def test_parse_bind_propagates_malformed_numeric_binary_error():
    payload = _bind_payload(b"\x00\x00")
    with pytest.raises(ParamDecodeError) as exc:
        proto.parse_bind_parameters(payload, param_oids=[proto.OID_NUMERIC])
    assert exc.value.sqlstate == "22P03"


@pytest.mark.parametrize(
    ("oid", "payload"),
    [
        (proto.OID_TIMESTAMP, struct.pack("!q", 2**63 - 1)),    # 'infinity'
        (proto.OID_TIMESTAMPTZ, struct.pack("!q", -(2**63))),   # '-infinity'
        (proto.OID_DATE, struct.pack("!i", 2**31 - 1)),         # 'infinity'
        (proto.OID_DATE, struct.pack("!i", -(2**31))),          # '-infinity'
    ],
)
def test_binary_infinite_datetime_is_stable_error(oid, payload):
    """Bug-9452: an infinite or out-of-range binary date/timestamp raised
    OverflowError, which the Bind handler does not catch, so the connection
    dropped. It is now a ParamDecodeError (22008)."""
    with pytest.raises(ParamDecodeError) as exc:
        _decode_binary_param(payload, oid)
    assert exc.value.sqlstate == "22008"
