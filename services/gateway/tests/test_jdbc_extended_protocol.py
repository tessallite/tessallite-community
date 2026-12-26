"""Unit tests for JDBC extended query protocol — parameter binding, substitution, statement caching."""
from __future__ import annotations

import datetime as _dt
import decimal
import struct

import pytest

from src.jdbc import protocol as proto
from src.jdbc.server import _substitute_params


# ---------------------------------------------------------------------------
# Helpers — build Bind payloads
# ---------------------------------------------------------------------------


def _build_bind_payload(
    portal: str = "",
    stmt: str = "",
    format_codes: list[int] | None = None,
    params: list[bytes | None] | None = None,
    result_formats: list[int] | None = None,
) -> bytes:
    """Construct a Bind message payload for testing."""
    buf = portal.encode() + b"\x00"
    buf += stmt.encode() + b"\x00"

    fcs = format_codes or []
    buf += struct.pack("!H", len(fcs))
    for fc in fcs:
        buf += struct.pack("!H", fc)

    ps = params or []
    buf += struct.pack("!H", len(ps))
    for p in ps:
        if p is None:
            buf += struct.pack("!i", -1)
        else:
            buf += struct.pack("!I", len(p)) + p

    rfs = result_formats or []
    buf += struct.pack("!H", len(rfs))
    for rf in rfs:
        buf += struct.pack("!H", rf)

    return buf


# ===================================================================
# parse_bind_parameters
# ===================================================================


class TestParseBindParameters:
    def test_no_params(self):
        payload = _build_bind_payload()
        portal, stmt, params, rfmt = proto.parse_bind_parameters(payload)
        assert portal == ""
        assert stmt == ""
        assert params == []
        assert rfmt == []

    def test_single_text_param(self):
        payload = _build_bind_payload(params=[b"hello"])
        _, _, params, _ = proto.parse_bind_parameters(payload)
        assert params == ["hello"]

    def test_multiple_text_params(self):
        payload = _build_bind_payload(params=[b"42", b"world", b"3.14"])
        _, _, params, _ = proto.parse_bind_parameters(payload)
        assert params == ["42", "world", "3.14"]

    def test_null_param(self):
        payload = _build_bind_payload(params=[b"a", None, b"c"])
        _, _, params, _ = proto.parse_bind_parameters(payload)
        assert params == ["a", None, "c"]

    def test_portal_and_statement_names(self):
        payload = _build_bind_payload(portal="p1", stmt="s1", params=[b"x"])
        portal, stmt, params, _ = proto.parse_bind_parameters(payload)
        assert portal == "p1"
        assert stmt == "s1"
        assert params == ["x"]

    def test_binary_int4(self):
        # Wave C #6: binary params are decoded strictly by their DECLARED OID
        # (never a byte-length guess), so the test declares the type as pgwire does.
        raw = struct.pack("!i", 99)
        payload = _build_bind_payload(format_codes=[1], params=[raw])
        _, _, params, _ = proto.parse_bind_parameters(payload, param_oids=[proto.OID_INT4])
        assert params == ["99"]

    def test_binary_bool(self):
        payload = _build_bind_payload(format_codes=[1], params=[b"\x01"])
        _, _, params, _ = proto.parse_bind_parameters(payload, param_oids=[proto.OID_BOOL])
        assert params == ["true"]

        payload = _build_bind_payload(format_codes=[1], params=[b"\x00"])
        _, _, params, _ = proto.parse_bind_parameters(payload, param_oids=[proto.OID_BOOL])
        assert params == ["false"]

    def test_mixed_format_codes(self):
        int_val = struct.pack("!i", 7)
        payload = _build_bind_payload(
            format_codes=[0, 1],
            params=[b"text_val", int_val],
        )
        _, _, params, _ = proto.parse_bind_parameters(
            payload, param_oids=[proto.OID_TEXT, proto.OID_INT4],
        )
        assert params == ["text_val", "7"]

    def test_single_format_code_applies_to_all(self):
        payload = _build_bind_payload(
            format_codes=[0],
            params=[b"a", b"b"],
        )
        _, _, params, _ = proto.parse_bind_parameters(payload)
        assert params == ["a", "b"]

    def test_empty_string_param(self):
        payload = _build_bind_payload(params=[b""])
        _, _, params, _ = proto.parse_bind_parameters(payload)
        assert params == [""]

    def test_result_format_codes_binary(self):
        payload = _build_bind_payload(result_formats=[1])
        _, _, _, rfmt = proto.parse_bind_parameters(payload)
        assert rfmt == [1]

    def test_result_format_codes_mixed(self):
        payload = _build_bind_payload(result_formats=[0, 1, 1])
        _, _, _, rfmt = proto.parse_bind_parameters(payload)
        assert rfmt == [0, 1, 1]

    @pytest.mark.parametrize("value", [b"EMEA", None])
    def test_invalid_input_format_is_rejected_even_for_null(self, value):
        """Bug-10997. Test escape: only valid formats were decoded.
        Guard: real Bind decoder validates instructions before cells. Tier: T2.
        """
        payload = _build_bind_payload(format_codes=[2], params=[value])
        with pytest.raises(proto.ParamDecodeError) as error:
            proto.parse_bind_parameters(payload, param_oids=[proto.OID_TEXT])
        assert error.value.sqlstate == "22023"

    @pytest.mark.parametrize("values,formats", [([b"EMEA"], [0, 1]), ([None], [0, 1]),
                                               ([b"EMEA", b"NA", None], [0, 1])])
    def test_input_format_vector_matches_parameter_values(self, values, formats):
        with pytest.raises(proto.ParamDecodeError) as error:
            proto.parse_bind_parameters(_build_bind_payload(format_codes=formats, params=values),
                                        param_oids=[proto.OID_TEXT] * len(values))
        assert error.value.sqlstate == "08P01"


# ===================================================================
# parameter_description
# ===================================================================


class TestParameterDescription:
    def test_empty(self):
        msg = proto.parameter_description()
        assert msg[0:1] == b"t"
        payload = msg[5:]
        count = struct.unpack("!H", payload[:2])[0]
        assert count == 0

    def test_with_oids(self):
        msg = proto.parameter_description([23, 25])
        payload = msg[5:]
        count = struct.unpack("!H", payload[:2])[0]
        assert count == 2
        oid1 = struct.unpack("!I", payload[2:6])[0]
        oid2 = struct.unpack("!I", payload[6:10])[0]
        assert oid1 == 23
        assert oid2 == 25


# ===================================================================
# Binary data_row encoding
# ===================================================================


class TestBinaryDataRow:
    @pytest.mark.parametrize("value", ["EMEA", None])
    def test_invalid_output_format_is_not_text_or_null_fallback(self, value):
        """Bug-10997: even an all-NULL tuple prepares output formats. Tier: T2."""
        with pytest.raises(proto.BinaryEncodeError) as error:
            proto.data_row([value], result_formats=[2], col_oids=[proto.OID_TEXT])
        assert error.value.sqlstate == "22023"

    def test_text_format_default(self):
        msg = proto.data_row(["hello"])
        assert msg[0:1] == b"D"
        payload = msg[5:]
        count = struct.unpack("!H", payload[:2])[0]
        assert count == 1
        vlen = struct.unpack("!I", payload[2:6])[0]
        assert payload[6:6 + vlen] == b"hello"

    @pytest.mark.parametrize(("oid", "expected"), [
        (proto.OID_TIMESTAMPTZ, "2024-01-01 00:00:00+00:00"),
        (proto.OID_TIMESTAMP, "2024-01-01 00:00:00"),
        (proto.OID_TEXT, "2024-01-01T00:00:00Z"),
    ])
    def test_temporal_text_uses_the_declared_wire_type(self, oid, expected):
        """Bug-13239: JSON's Z must not become 42 seconds in a PostgreSQL client."""
        msg = proto.data_row(["2024-01-01T00:00:00Z"], col_oids=[oid])
        payload = msg[5:]
        length = struct.unpack("!I", payload[2:6])[0]
        assert payload[6:6 + length].decode() == expected

    @pytest.mark.parametrize("value", ["infinity", "2024-01-01 00:00:00 UTC"])
    def test_timestamp_text_passes_through_unrecognised_source_spelling(self, value):
        msg = proto.data_row([value], col_oids=[proto.OID_TIMESTAMP])
        payload = msg[5:]
        length = struct.unpack("!I", payload[2:6])[0]
        assert payload[6:6 + length].decode() == value

    def test_timestamp_offset_is_converted_before_removing_timezone(self):
        msg = proto.data_row(["2024-01-01T05:00:00+05:00"], col_oids=[proto.OID_TIMESTAMP])
        payload = msg[5:]
        length = struct.unpack("!I", payload[2:6])[0]
        assert payload[6:6 + length].decode() == "2024-01-01 00:00:00"

        binary = proto.data_row(
            ["2024-01-01T05:00:00+05:00"], result_formats=[1],
            col_oids=[proto.OID_TIMESTAMP],
        )
        assert struct.unpack("!q", binary[-8:])[0] == 757382400000000

    @pytest.mark.parametrize("source,expected,west_seconds", [
        ("12:34:56.123456Z", "12:34:56.123456+00:00", 0),
        ("12:34:56.123456+01:30", "12:34:56.123456+01:30", -5400),
    ])
    def test_timetz_text_and_binary_follow_postgres_wire_rules(self, source, expected, west_seconds):
        """Bug-13378: ISO Z must be rendered as a numeric time-zone offset."""
        micros = (12 * 3600 + 34 * 60 + 56) * 1_000_000 + 123456
        for result_format in (0, 1):
            message = proto.data_row([source], result_formats=[result_format],
                                     col_oids=[proto.OID_TIMETZ])
            description = proto.row_description([("ran_at", proto.OID_TIMETZ)],
                                                 [result_format])
            assert struct.unpack("!I", description[-12:-8])[0] == proto.OID_TIMETZ
            payload = message[5:]
            assert struct.unpack("!H", payload[:2])[0] == 1
            length = struct.unpack("!I", payload[2:6])[0]
            value = payload[6:6 + length]
            if result_format == 0:
                assert value.decode("ascii") == expected
            else:
                assert length == 12
                assert struct.unpack("!qi", value) == (micros, west_seconds)

    def test_binary_int4(self):
        msg = proto.data_row(["42"], result_formats=[1], col_oids=[23])
        payload = msg[5:]
        count = struct.unpack("!H", payload[:2])[0]
        assert count == 1
        vlen = struct.unpack("!I", payload[2:6])[0]
        assert vlen == 4
        val = struct.unpack("!i", payload[6:10])[0]
        assert val == 42

    def test_binary_int8(self):
        msg = proto.data_row(["999"], result_formats=[1], col_oids=[proto.OID_INT8])
        payload = msg[5:]
        vlen = struct.unpack("!I", payload[2:6])[0]
        assert vlen == 8
        val = struct.unpack("!q", payload[6:14])[0]
        assert val == 999

    def test_binary_float8(self):
        msg = proto.data_row(["3.14"], result_formats=[1], col_oids=[proto.OID_FLOAT8])
        payload = msg[5:]
        vlen = struct.unpack("!I", payload[2:6])[0]
        assert vlen == 8
        val = struct.unpack("!d", payload[6:14])[0]
        assert abs(val - 3.14) < 1e-10

    def test_binary_text_fallback(self):
        msg = proto.data_row(["hello"], result_formats=[1], col_oids=[proto.OID_TEXT])
        payload = msg[5:]
        vlen = struct.unpack("!I", payload[2:6])[0]
        assert payload[6:6 + vlen] == b"hello"

    def test_null_value(self):
        msg = proto.data_row([None], result_formats=[1], col_oids=[23])
        payload = msg[5:]
        vlen = struct.unpack("!i", payload[2:6])[0]
        assert vlen == -1


def _row_description_format_codes(msg: bytes) -> list[int]:
    """Extract the per-column format code from a RowDescription ('T') message."""
    assert msg[0:1] == b"T"
    payload = msg[5:]
    n = struct.unpack("!H", payload[:2])[0]
    off = 2
    fmts: list[int] = []
    for _ in range(n):
        end = payload.index(b"\x00", off)
        off = end + 1            # name
        off += 4                 # table OID
        off += 2                 # column attr number
        off += 4                 # type OID
        off += 2                 # type size
        off += 4                 # type modifier
        fmts.append(struct.unpack("!H", payload[off:off + 2])[0])
        off += 2
    return fmts


class TestBug3655NumericDateTimestampLockstep:
    """The advertised result format and the emitted payload stay in lockstep.

    That contract is unchanged; the MECHANISM that upholds it changed with
    Bug-9433's lane. Bug-3655 originally kept lockstep by DOWNGRADING
    NUMERIC/DATE/TIME/TIMESTAMP to text format 0 whenever a client asked for
    binary, because the gateway had no binary encoder for them. That works only
    for a client that reads the RowDescription the gateway sends alongside the
    rows. A prepared-statement client (asyncpg, psycopg3) does not: it fixes its
    result formats from the STATEMENT description at Bind time and never
    re-reads them, so it asked for binary NUMERIC, received text, and decoded
    garbage — verified against a real asyncpg client as
    ``insufficient data in buffer``.

    The gateway now implements the six encoders (``protocol._encode_binary_value``),
    so a requested binary format is HONOURED rather than declined, and lockstep
    is proved by decoding the payload back to the exact input value. An OID with
    no binary encoder is refused explicitly instead of silently downgraded.
    """

    def test_row_description_honours_binary_for_numeric(self):
        cols = [("revenue", proto.OID_NUMERIC), ("qty", proto.OID_INT4)]
        msg = proto.row_description(cols, result_formats=[1])
        assert _row_description_format_codes(msg) == [1, 1]

    def test_row_description_honours_binary_for_date_and_timestamp(self):
        cols = [
            ("d", proto.OID_DATE),
            ("ts", proto.OID_TIMESTAMP),
            ("tstz", proto.OID_TIMESTAMPTZ),
        ]
        msg = proto.row_description(cols, result_formats=[1])
        assert _row_description_format_codes(msg) == [1, 1, 1]

    def test_oid_with_no_encoder_refuses_binary_instead_of_downgrading(self):
        """An OID absent from the encoder allow-list keeps the requested binary
        format in RowDescription and fails explicitly before emitting a value."""
        unencodable = 3802  # jsonb — the gateway has no binary encoder for it
        assert unencodable not in proto._BINARY_ENCODABLE_OIDS
        msg = proto.row_description([("doc", unencodable)], result_formats=[1])
        assert _row_description_format_codes(msg) == [1]
        with pytest.raises(proto.BinaryEncodeError) as error:
            proto.validate_result_formats([unencodable], [1])
        assert error.value.sqlstate == "0A000"
        with pytest.raises(proto.BinaryEncodeError) as error:
            proto.data_row(["{}"], result_formats=[1], col_oids=[unencodable])
        assert error.value.sqlstate == "0A000"

    def test_data_row_emits_decodable_binary_numeric_when_binary_requested(self):
        msg = proto.data_row(
            ["123.45"], result_formats=[1], col_oids=[proto.OID_NUMERIC],
        )
        payload = msg[5:]
        vlen = struct.unpack("!I", payload[2:6])[0]
        value = payload[6:6 + vlen]
        assert value != b"123.45", "text payload under a binary format code"
        ndigits, weight, sign, dscale = struct.unpack("!hhHh", value[:8])
        digits = [
            struct.unpack("!h", value[8 + 2 * i:10 + 2 * i])[0]
            for i in range(ndigits)
        ]
        # 123.45 -> base-10000 digit words [123, 4500], weight 0, dscale 2.
        assert (digits, weight, sign, dscale) == ([123, 4500], 0, 0x0000, 2)

    def test_data_row_emits_decodable_binary_date_when_binary_requested(self):
        msg = proto.data_row(
            ["2025-01-15"], result_formats=[1], col_oids=[proto.OID_DATE],
        )
        payload = msg[5:]
        vlen = struct.unpack("!I", payload[2:6])[0]
        value = payload[6:6 + vlen]
        assert vlen == 4, "PG binary DATE is a 4-byte day offset"
        days = struct.unpack("!i", value)[0]
        assert days == (_dt.date(2025, 1, 15) - _dt.date(2000, 1, 1)).days

    def test_row_description_and_data_row_agree_for_mixed_columns(self):
        cols = [
            ("revenue", proto.OID_NUMERIC),
            ("qty", proto.OID_INT4),
            ("ts", proto.OID_TIMESTAMP),
        ]
        rd = proto.row_description(cols, result_formats=[1])
        fmts = _row_description_format_codes(rd)
        dr = proto.data_row(
            ["100.5", "7", "2025-01-15 00:00:00"],
            result_formats=[1],
            col_oids=[proto.OID_NUMERIC, proto.OID_INT4, proto.OID_TIMESTAMP],
        )
        payload = dr[5:]
        off = 2
        widths = []
        for expected_fmt in fmts:
            vlen = struct.unpack("!I", payload[off:off + 4])[0]
            off += 4
            off += vlen
            assert expected_fmt == 1, "every column here has a binary encoder"
            widths.append(vlen)
        # INT4 is 4 bytes, TIMESTAMP is an 8-byte microsecond offset, and the
        # NUMERIC digit array is neither its text form nor a fixed width.
        assert widths[1] == 4
        assert widths[2] == 8
        assert widths[0] != len("100.5")

    def test_unencodable_value_refuses_instead_of_emitting_text(self):
        """A value that cannot be binary-encoded raises rather than falling back
        to text bytes, which the client would parse as binary and corrupt."""
        with pytest.raises(proto.BinaryEncodeError):
            proto.data_row(
                ["not-a-number"], result_formats=[1], col_oids=[proto.OID_NUMERIC],
            )
        with pytest.raises(proto.BinaryEncodeError):
            proto.data_row(
                ["abc"], result_formats=[1], col_oids=[proto.OID_INT4],
            )


def _decode_binary_numeric(payload: bytes) -> decimal.Decimal:
    """Decode a PG binary NUMERIC payload back to an exact Decimal."""
    ndigits, weight, sign, _dscale = struct.unpack("!hhHh", payload[:8])
    digits = [
        struct.unpack("!h", payload[8 + 2 * i:10 + 2 * i])[0]
        for i in range(ndigits)
    ]
    with decimal.localcontext() as ctx:
        ctx.prec = 200
        value = sum(
            (
                decimal.Decimal(d) * (decimal.Decimal(10000) ** (weight - i))
                for i, d in enumerate(digits)
            ),
            decimal.Decimal(0),
        )
        if sign == proto._NUMERIC_NEG:
            value = -value
        return +value


class TestL1B1BinaryNumericPrecision:
    """L1-B1 — binary NUMERIC must not round wide values."""

    @pytest.mark.parametrize(
        "text",
        [
            "12345678901234567890123456789",
            "123456789012345678901234567890",
            "999999999999999999999999999999.99",
            "12345678901234567890123456789.123456789",
            "0.1234567890123456789012345678901",
            "-99999999999999999999999999999999999999",
        ],
    )
    def test_binary_numeric_preserves_more_than_28_significant_digits(self, text):
        payload = proto._encode_binary_value(text, proto.OID_NUMERIC)
        assert _decode_binary_numeric(payload) == decimal.Decimal(text)

    @pytest.mark.parametrize(
        ("text", "digits", "weight", "dscale"),
        [
            ("0.5", [5000], -1, 1),
            ("0.00005", [5000], -2, 5),
            ("0.000000001", [1000], -3, 9),
        ],
    )
    def test_sub_one_values_emit_no_leading_zero_digit_word(
        self, text, digits, weight, dscale
    ):
        payload = proto._encode_binary_value(text, proto.OID_NUMERIC)
        got_ndigits, got_weight, _sign, got_dscale = struct.unpack("!hhHh", payload[:8])
        got_digits = [
            struct.unpack("!h", payload[8 + 2 * i:10 + 2 * i])[0]
            for i in range(got_ndigits)
        ]
        assert (got_digits, got_weight, got_dscale) == (digits, weight, dscale)
        assert _decode_binary_numeric(payload) == decimal.Decimal(text)

    def test_binary_numeric_is_independent_of_ambient_context(self):
        text = "123456789.987654321"
        wide = proto._encode_binary_value(text, proto.OID_NUMERIC)
        with decimal.localcontext() as ctx:
            ctx.prec = 5
            narrow = proto._encode_binary_value(text, proto.OID_NUMERIC)
        assert narrow == wide

    def test_out_of_range_scale_is_typed_binary_error(self):
        huge_scale = "0." + "1" * 40000
        with pytest.raises(proto.BinaryEncodeError):
            proto._encode_binary_value(huge_scale, proto.OID_NUMERIC)


# ===================================================================
# _substitute_params
# ===================================================================


class TestSubstituteParams:
    def test_no_params(self):
        assert _substitute_params("SELECT 1", []) == "SELECT 1"

    def test_no_placeholders(self):
        assert _substitute_params("SELECT * FROM t", ["unused"]) == "SELECT * FROM t"

    def test_single_string_param(self):
        result = _substitute_params("SELECT * FROM t WHERE name = $1", ["Alice"])
        assert result == "SELECT * FROM t WHERE name = 'Alice'"

    def test_numeric_text_param_without_oid(self):
        result = _substitute_params("SELECT * FROM t WHERE id = $1", ["42"])
        assert result == "SELECT * FROM t WHERE id = '42'"

    def test_single_float_param(self):
        result = _substitute_params("SELECT * FROM t WHERE price > $1", ["9.99"])
        assert result == "SELECT * FROM t WHERE price > '9.99'"

    def test_null_param(self):
        result = _substitute_params("SELECT * FROM t WHERE x = $1", [None])
        assert result == "SELECT * FROM t WHERE x = NULL"

    def test_multiple_params(self):
        result = _substitute_params(
            "SELECT * FROM t WHERE a = $1 AND b = $2 AND c = $3",
            ["hello", "42", None],
        )
        assert result == "SELECT * FROM t WHERE a = 'hello' AND b = '42' AND c = NULL"

    def test_string_with_quotes(self):
        result = _substitute_params("SELECT $1", ["it's a test"])
        assert result == "SELECT 'it''s a test'"

    def test_sql_injection_attempt(self):
        result = _substitute_params("SELECT $1", ["'); DROP TABLE users; --"])
        assert result == "SELECT '''); DROP TABLE users; --'"

    def test_param_index_out_of_range(self):
        result = _substitute_params("SELECT $1, $5", ["only_one"])
        assert result == "SELECT 'only_one', $5"

    def test_negative_number(self):
        result = _substitute_params("SELECT $1", ["-7"])
        assert result == "SELECT '-7'"

    def test_scientific_notation_quoted_without_numeric_oid(self):
        # F-001-06: scientific notation is not a strict SQL numeric literal and
        # no numeric OID was declared, so it is quoted as text (the report's
        # recommended `^-?\d+(\.\d+)?$` validation rejects it).
        result = _substitute_params("SELECT $1", ["1.5e3"])
        assert result == "SELECT '1.5e3'"

    def test_nan_treated_as_string(self):
        result = _substitute_params("SELECT $1", ["NaN"])
        assert result == "SELECT 'NaN'"

    def test_infinity_treated_as_string(self):
        result = _substitute_params("SELECT $1", ["Infinity"])
        assert result == "SELECT 'Infinity'"

    # --- F-001-06: declared parameter OID governs quoting ---

    def test_leading_zero_text_param_quoted_without_oid(self):
        # Zip code "00123": without a numeric OID it must stay text so the
        # leading zeros survive (strict regex rejects "00123").
        result = _substitute_params("SELECT $1", ["00123"])
        assert result == "SELECT '00123'"

    def test_underscore_number_quoted(self):
        # "1_000" is a PG15 syntax error if inlined raw; quote it instead.
        result = _substitute_params("SELECT $1", ["1_000"])
        assert result == "SELECT '1_000'"

    def test_text_oid_forces_quoting_of_numeric_looking_value(self):
        from src.jdbc import protocol as proto
        result = _substitute_params("SELECT $1", ["00123"], [proto.OID_TEXT])
        assert result == "SELECT '00123'"

    def test_numeric_oid_inlines_valid_number(self):
        from src.jdbc import protocol as proto
        result = _substitute_params("SELECT $1", ["42"], [proto.OID_INT4])
        assert result == "SELECT 42"

    def test_numeric_oid_quotes_invalid_number(self):
        # Numeric OID declared but the value is not a strict number → quote so
        # malformed raw SQL never reaches the source.
        from src.jdbc import protocol as proto
        result = _substitute_params("SELECT $1", ["1_000"], [proto.OID_INT8])
        assert result == "SELECT '1_000'"

    def test_param_10_does_not_conflict_with_param_1(self):
        params = [f"p{i}" for i in range(10)]
        result = _substitute_params("SELECT $1, $10", params)
        assert result == "SELECT 'p0', 'p9'"

    def test_repeated_param(self):
        result = _substitute_params("SELECT $1, $1", ["val"])
        assert result == "SELECT 'val', 'val'"

    def test_date_string(self):
        result = _substitute_params("SELECT $1", ["2024-01-15"])
        assert result == "SELECT '2024-01-15'"

    def test_uuid_string(self):
        result = _substitute_params("SELECT $1", ["a1b2c3d4-e5f6-7890-abcd-ef1234567890"])
        assert result == "SELECT 'a1b2c3d4-e5f6-7890-abcd-ef1234567890'"


# ===================================================================
# Statement caching (via PGWireServer._statements)
# ===================================================================


class TestStatementCache:
    def _make_server(self):
        from src.jdbc.server import PGWireServer
        return PGWireServer()

    def test_named_statement_persists(self):
        srv = self._make_server()
        srv._statements["my_stmt"] = "SELECT $1 FROM t"
        assert "my_stmt" in srv._statements
        assert srv._statements["my_stmt"] == "SELECT $1 FROM t"

    def test_unnamed_replaces_previous(self):
        srv = self._make_server()
        srv._statements[""] = "SELECT 1"
        srv._statements[""] = "SELECT 2"
        assert srv._statements[""] == "SELECT 2"

    def test_close_removes_named_statement(self):
        srv = self._make_server()
        srv._statements["s1"] = "SELECT 1"
        srv._statements["s2"] = "SELECT 2"
        payload = b"S" + b"s1\x00"
        close_type = chr(payload[0])
        close_name = payload[1:].rstrip(b"\x00").decode("utf-8", errors="replace")
        if close_type == "S" and close_name in srv._statements:
            del srv._statements[close_name]
        assert "s1" not in srv._statements
        assert "s2" in srv._statements

    def test_close_portal_does_not_remove_statement(self):
        srv = self._make_server()
        srv._statements["s1"] = "SELECT 1"
        payload = b"P" + b"s1\x00"
        close_type = chr(payload[0])
        close_name = payload[1:].rstrip(b"\x00").decode("utf-8", errors="replace")
        if close_type == "S" and close_name in srv._statements:
            del srv._statements[close_name]
        assert "s1" in srv._statements


# ===================================================================
# _try_constant_select
# ===================================================================


class TestTryConstantSelect:
    def _make_server(self):
        from src.jdbc.server import PGWireServer
        return PGWireServer()

    def test_select_1(self):
        result = self._make_server()._try_constant_select("SELECT 1")
        assert result is not None
        cols, rows = result
        assert cols == [("?column?", 23)]
        assert rows == [["1"]]

    def test_select_1_semicolon(self):
        result = self._make_server()._try_constant_select("SELECT 1;")
        assert result is not None
        _, rows = result
        assert rows == [["1"]]

    def test_select_negative_int(self):
        result = self._make_server()._try_constant_select("SELECT -42")
        assert result is not None
        cols, rows = result
        assert cols == [("?column?", 23)]
        assert rows == [["-42"]]

    def test_select_string(self):
        result = self._make_server()._try_constant_select("SELECT 'hello'")
        assert result is not None
        cols, rows = result
        assert cols == [("?column?", 25)]
        assert rows == [["hello"]]

    def test_select_with_from_returns_none(self):
        result = self._make_server()._try_constant_select("SELECT id FROM users")
        assert result is None

    def test_non_select_returns_none(self):
        result = self._make_server()._try_constant_select("INSERT INTO t VALUES (1)")
        assert result is None

    def test_empty_string_returns_none(self):
        result = self._make_server()._try_constant_select("")
        assert result is None

    def test_select_version_style_is_not_echoed(self):
        # F-001-05: a function call is NOT a literal projection. The local
        # constant handler returns None (the expression is delegated to the
        # catalogue SQLite engine) instead of echoing "version()" as data.
        result = self._make_server()._try_constant_select("SELECT version()")
        assert result is None

    def test_arithmetic_is_not_echoed(self):
        # F-001-05: SELECT 1+1 must not echo "1+1" as text.
        assert self._make_server()._try_constant_select("SELECT 1+1") is None

    def test_select_alias_is_honoured(self):
        # F-001-05: SELECT 1 AS one → column "one", value 1.
        result = self._make_server()._try_constant_select("SELECT 1 AS one")
        assert result is not None
        cols, rows = result
        assert cols == [("one", 23)]
        assert rows == [["1"]]

    def test_select_multiple_literals(self):
        # F-001-05: SELECT 1, 2 → two columns, not one "1, 2" text column.
        result = self._make_server()._try_constant_select("SELECT 1, 2")
        assert result is not None
        cols, rows = result
        assert len(cols) == 2
        assert rows == [["1", "2"]]

    @pytest.mark.parametrize("sql", [
        "SELECT 1 WHERE FALSE", "SELECT 1 LIMIT 0", "SELECT 1 OFFSET 1",
        "SELECT 1 FROM (SELECT 1 UNION ALL SELECT 2) AS t",
        "SELECT x FROM (VALUES (1), (2)) AS v(x)",
    ])
    def test_cardinality_clauses_are_not_literal_shortcuts(self, sql):
        assert self._make_server()._try_constant_select(sql) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("sql, expected", [
    ("SELECT 1 WHERE FALSE", []),
    ("SELECT 1 WHERE 0.1 = 0.10", [["1"]]),
    ("SELECT 1 LIMIT 0", []),
    ("SELECT 1 OFFSET 1", []),
    ("VALUES (1), (2)", [["1"], ["2"]]),
    ("SELECT x FROM (VALUES (1), (2)) AS v(x)", [["1"], ["2"]]),
    ("SELECT 1 FROM (SELECT 1 UNION ALL SELECT 2) AS t", [["1"], ["1"]]),
    ("SELECT 2.0 AS n UNION SELECT 10.0 UNION SELECT 2.00 ORDER BY n", [["2.0"], ["10.0"]]),
    ("SELECT n FROM (VALUES (10.0), (2.0)) AS v(n) WHERE n < 3", [["2.0"]]),
    # Bug-18031: computed decimals compare and sort by value, in every clause.
    ("SELECT 2.0 + 0.0 AS n UNION ALL SELECT 10.0 + 0.0 ORDER BY n", [["2.0"], ["10.0"]]),
    ("SELECT 10.0 + 0.0 AS n UNION ALL SELECT 2 UNION ALL SELECT 9.5 ORDER BY n",
     [["2"], ["9.5"], ["10.0"]]),
    ("SELECT 0.12345678901234567890 AS n UNION SELECT 0.12345678901234567891 ORDER BY n DESC",
     [["0.12345678901234567891"], ["0.12345678901234567890"]]),
    ("SELECT * FROM (VALUES (1), (20)) AS v UNION ALL SELECT 3.0 + 0.5 ORDER BY 1",
     [["1"], ["3.5"], ["20"]]),
    ("SELECT COUNT(*), MAX(n) FROM (SELECT 2.0 + 0.0 AS n UNION ALL SELECT 10.0 UNION ALL SELECT 2.00) AS v "
     "GROUP BY n ORDER BY n", [["2", "2.0"], ["1", "10.0"]]),
    ("SELECT n FROM (SELECT 2.0 + 0.0 AS n UNION ALL SELECT 10.0 + 0.0) AS v WHERE n > 9 AND n IN (10, 11)",
     [["10.0"]]),
    ("SELECT 1 WHERE 0.1 + 0.2 = 0.3 AND 2.5 + 0 > 1.5::float8 AND 2.0 + 0 IN (SELECT 2)", [["1"]]),
    ("SELECT row_number() OVER (ORDER BY n), SUM(n) OVER () FROM (VALUES (10.0), (2.0)) AS v(n) ORDER BY n",
     [["1", "12.0"], ["2", "12.0"]]),
    ("SELECT CASE 2.0 + 0 WHEN 2 THEN 'a' ELSE 'b' END, NULLIF(2.0 + 0, 2), GREATEST(2.0 + 0, 10)",
     [["a", None, "10"]]),
    # Bug-19443: the decimal remainder and rounding functions are PostgreSQL's.
    ("SELECT 5.5 % 2, -5.5 % 2, floor(2.5), floor(-2.5), ceil(2.1), round(2.5), round(2.345, 2)",
     [["1.5", "-1.5", "2", "-3", "3", "3", "2.35"]]),
    # ANY and ALL over a query: an empty query decides, and NULL leaves the answer unknown.
    ("SELECT 3 > ALL (SELECT 2), 3 > ALL (SELECT 5), 3 > ALL (SELECT NULL::int), 3 > ALL (SELECT 2 WHERE FALSE), "
     "3 > ANY (SELECT 2 WHERE FALSE), 3 < ANY (SELECT 1 UNION ALL SELECT NULL), 3 <> ANY (SELECT 3)",
     [["t", "f", None, "t", "f", None, "f"]]),
    ("SELECT 10.0 >= ALL (SELECT 2.50 UNION ALL SELECT 10), 2.5 = ALL (SELECT 2.50)", [["t", "t"]]),
    ("SELECT n FROM (VALUES (1), (2), (3)) AS v(n) WHERE n >= ALL (SELECT 2 UNION ALL SELECT n)", [["2"], ["3"]]),
    ("WITH a AS (SELECT 2.0 AS n), b AS (SELECT n + 0.5 AS m FROM a) SELECT m FROM b JOIN a ON TRUE", [["2.5"]]),
    ("SELECT 1", [["1"]]),
])
async def test_scalar_statements_keep_their_real_cardinality(sql, expected):
    """Bug-14185. Formatting numeric results preserves set and filter semantics."""
    from src.jdbc.catalogue import CatalogueDB
    from src.jdbc.server import PGWireServer

    server = PGWireServer()
    server._catalogue = CatalogueDB([], {})
    try:
        columns, rows, error = await server._execute_for_extended(sql)
        assert error is None
        assert columns and rows == expected
    finally:
        server._catalogue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("sql, oid, expected_rows", [
    ("VALUES (1), (2)", proto.OID_INT4, [["1"], ["2"]]),
    ("SELECT * FROM (VALUES (1), (2))", proto.OID_INT4, [["1"], ["2"]]),
    ("VALUES (1), (2.5)", proto.OID_NUMERIC, [["1"], ["2.5"]]),
    ("VALUES (1.234567890123456789e-7), (-0.000)", proto.OID_NUMERIC,
     [["0.0000001234567890123456789"], ["0.000"]]),
    ("SELECT * FROM (VALUES (1), (2.5))", proto.OID_NUMERIC, [["1"], ["2.5"]]),
    ("VALUES (NULL), (2)", proto.OID_INT4, [[None], ["2"]]),
    ("SELECT * FROM (VALUES (NULL), (2))", proto.OID_INT4, [[None], ["2"]]),
    ("VALUES\n(1), (2)", proto.OID_INT4, [["1"], ["2"]]),
    ("VALUES\t(1), (2)", proto.OID_INT4, [["1"], ["2"]]),
    ("SELECT 1 UNION ALL SELECT '2'", proto.OID_INT4, [["1"], ["2"]]),
    ("WITH a(column1) AS (SELECT 1 UNION ALL SELECT 2) SELECT column1 FROM a", proto.OID_INT4, [["1"], ["2"]]),
])
async def test_table_free_set_describes_common_cell_type(sql, oid, expected_rows):
    """Bug-13366, Bug-13390: Describe and Execute share the local common type."""
    from src.jdbc.catalogue import CatalogueDB
    from src.jdbc.server import PGWireServer

    server = PGWireServer()
    server._catalogue = CatalogueDB([], {})
    try:
        name = "?column?" if sql.startswith("SELECT 1 UNION") else "column1"
        assert await server._describe_columns_for_client(sql) == [(name, oid)]
        columns, rows, error = await server._execute_for_extended(sql)
        assert error is None
        assert columns == [(name, oid)]
        assert rows == expected_rows
        for row in rows:
            assert proto.data_row(row, result_formats=[1], col_oids=[oid])
    finally:
        server._catalogue.close()


@pytest.mark.parametrize("sql, oid", [
    ("SELECT 1 UNION SELECT 2.5", proto.OID_NUMERIC),
    ("SELECT NULL UNION SELECT 2", proto.OID_INT4),
    ("SELECT 1 UNION SELECT NULL", proto.OID_INT4),
    ("SELECT 1 UNION ALL SELECT '2'", proto.OID_INT4),
])
def test_set_operation_uses_common_type_of_branches(sql, oid):
    """Bug-13366, Bug-13390: UNION and VALUES share one result-type rule."""
    from src.jdbc.catalogue_sql import translate

    assert translate(sql).columns[0].oid == oid


@pytest.mark.asyncio
@pytest.mark.parametrize("sql, type_name", [
    ("SELECT 1 UNION ALL SELECT 'a'", "integer"),
    ("VALUES (1), ('a')", "integer"),
    ("SELECT 1 UNION ALL VALUES ('a')", "integer"),
    ("SELECT TRUE UNION ALL SELECT 'invalid'", "boolean"),
    ("VALUES (TRUE), ('invalid')", "boolean"),
    ("SELECT DATE '2024-01-01' UNION ALL SELECT 'invalid'", "date"),
    ("VALUES (DATE '2024-01-01'), ('invalid')", "date"),
])
async def test_invalid_unknown_set_literal_returns_postgres_value_error(sql, type_name):
    """Bug-13390: every set arm validates unknown text against its common type."""
    from src.jdbc.catalogue import CatalogueDB
    from src.jdbc.server import PGWireServer

    server = PGWireServer()
    server._catalogue = CatalogueDB([], {})
    try:
        assert await server._describe_columns_for_client(sql) is None
        columns, rows, error = await server._execute_for_extended(sql)
        assert columns is None and rows is None
        expected_sqlstate = "22007" if type_name == "date" else "22P02"
        assert error is not None and error[1] == expected_sqlstate
        assert f'invalid input syntax for type {type_name}:' in error[0]
    finally:
        server._catalogue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [
    "VALUES (1, 2), (3)",
    "SELECT * FROM (VALUES (1, 2), (3))",
])
async def test_values_rows_with_different_widths_report_postgres_syntax_error(sql):
    """Bug-13366: uneven VALUES lists return 42601 instead of an uncaught error."""
    from src.jdbc.catalogue import CatalogueDB
    from src.jdbc.server import PGWireServer

    server = PGWireServer()
    server._catalogue = CatalogueDB([], {})
    try:
        _columns, _rows, error = await server._execute_for_extended(sql)
        assert error is not None
        assert error[1] == "42601"
        assert "VALUES lists must all be the same length" in error[0]
    finally:
        server._catalogue.close()


@pytest.mark.asyncio
async def test_values_incompatible_type_categories_are_refused():
    """Bug-13366: incompatible VALUES cells return a datatype error."""
    from src.jdbc.catalogue import CatalogueDB
    from src.jdbc.server import PGWireServer

    server = PGWireServer()
    server._catalogue = CatalogueDB([], {})
    try:
        _columns, _rows, error = await server._execute_for_extended("VALUES (1), (TRUE)")
        assert error is not None
        assert error[1] == "42804"
        assert "cannot be matched" in error[0]
    finally:
        server._catalogue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,expected", [
    ("SELECT 1.20 + 2.30", "3.50"),
    ("SELECT 1.20 - 2.30", "-1.10"),
    ("SELECT 1.20 * 2.30", "2.7600"),
    ("SELECT 1.0 / 3", "0.33333333333333333333"),
    ("SELECT CAST(1.235 AS NUMERIC(4,2))", "1.24"),
    ("SELECT CAST(-0.004 AS NUMERIC(4,2))", "0.00"),
    ("SELECT -1.0 * 0", "0.0"),
    ("SELECT 0.000001 / 3", "0.000000333333333333333333"),
    ("SELECT -0.000", "0.000"),
    ("SELECT 1e-7", "0.0000001"),
    ("SELECT (1e-7)", "0.0000001"),
    ("SELECT (1.234567890123456789e-7)", "0.0000001234567890123456789"),
])
async def test_tableless_numeric_operators_and_casts_keep_postgres_scale(sql, expected):
    """Bug-13256 and Bug-14185. Exact numeric text keeps PostgreSQL's scale."""
    from src.jdbc.catalogue import CatalogueDB
    from src.jdbc.server import PGWireServer

    server = PGWireServer()
    server._catalogue = CatalogueDB([], {})
    try:
        columns, rows, error = await server._execute_for_extended(sql)
        assert error is None
        assert columns == [(columns[0][0], proto.OID_NUMERIC)]
        assert rows == [[expected]]
    finally:
        server._catalogue.close()


@pytest.mark.parametrize("literal, oid, expected", [
    ("1.5", proto.OID_NUMERIC, "1.5"),
    ("2147483648", proto.OID_INT8, "2147483648"),
    ("9223372036854775808", proto.OID_NUMERIC, "9223372036854775808"),
    ("-2147483648", proto.OID_INT4, "-2147483648"),
    ("-2147483649", proto.OID_INT8, "-2147483649"),
    ("-9223372036854775809", proto.OID_NUMERIC, "-9223372036854775809"),
    ("1.2345678901234567890123456789", proto.OID_NUMERIC, "1.2345678901234567890123456789"),
    ("1e3", proto.OID_NUMERIC, "1000"),
])
def test_literal_numeric_descriptors_and_binary_keep_exact_values(literal, oid, expected):
    from src.jdbc.server import PGWireServer

    columns, rows = PGWireServer()._try_constant_select(f"SELECT {literal}")
    assert columns == [("?column?", oid)]
    assert rows == [[expected]]
    assert proto.data_row(rows[0], result_formats=[1], col_oids=[oid])


# ===================================================================
# _count_param_placeholders
# ===================================================================


class TestCountParamPlaceholders:
    def test_no_params(self):
        from src.jdbc.server import _count_param_placeholders
        assert _count_param_placeholders("SELECT 1") == 0

    def test_single_param(self):
        from src.jdbc.server import _count_param_placeholders
        assert _count_param_placeholders("SELECT * FROM t WHERE x = $1") == 1

    def test_two_params(self):
        from src.jdbc.server import _count_param_placeholders
        assert _count_param_placeholders(
            "SELECT * FROM t WHERE a = $1 AND b = $2"
        ) == 2

    def test_gap_in_numbering_uses_max(self):
        from src.jdbc.server import _count_param_placeholders
        assert _count_param_placeholders("SELECT $1, $5") == 5

    def test_repeated_param(self):
        from src.jdbc.server import _count_param_placeholders
        assert _count_param_placeholders("SELECT $1, $1") == 1

    def test_ten_params(self):
        from src.jdbc.server import _count_param_placeholders
        assert _count_param_placeholders("SELECT $1, $10") == 10

    def test_information_schema_discover(self):
        from src.jdbc.server import _count_param_placeholders
        sql = (
            "SELECT table_schema, table_name, table_type "
            "FROM information_schema.tables "
            "WHERE table_schema NOT IN ('pg_catalog', 'information_schema') "
            "AND table_schema = $1 "
            "ORDER BY table_schema, table_name LIMIT 500"
        )
        assert _count_param_placeholders(sql) == 1


# ===================================================================
# sqlglot-based helpers
# ===================================================================


class TestExtractTablesViaSqlglot:
    """F-001-15: tests retargeted from the deleted ``_extract_first_table_*``
    helpers onto the production list extractor. F-001-04: unquoted names are
    case-folded to lowercase; quoted names keep their case.
    """

    @staticmethod
    def _extract(sql: str):
        from src.jdbc.server import PGWireServer
        return PGWireServer._extract_tables_via_sqlglot(sql)

    def test_simple_select(self):
        assert self._extract("SELECT * FROM users") == ["users"]

    def test_unquoted_uppercase_is_folded(self):
        # F-001-04: PostgreSQL folds unquoted identifiers to lowercase.
        assert self._extract("SELECT * FROM MODELX") == ["modelx"]

    def test_cte_query(self):
        sql = "WITH cte AS (SELECT id FROM orders) SELECT * FROM cte"
        assert "orders" in self._extract(sql)

    def test_subquery(self):
        sql = "SELECT * FROM (SELECT id FROM products) sub"
        assert "products" in self._extract(sql)

    def test_lateral_join(self):
        sql = "SELECT * FROM users u, LATERAL (SELECT * FROM orders WHERE orders.uid = u.id) o"
        assert self._extract(sql)

    def test_select_from_string_literal(self):
        """SELECT 'FROM' AS col has no real tables."""
        assert self._extract("SELECT 'FROM' AS col") == []

    def test_malformed_sql_returns_empty(self):
        assert self._extract("THIS IS NOT SQL AT ALL !!!") == []

    def test_quoted_schema_qualified_preserves_case(self):
        # Quoted identifiers stay case-sensitive (PG semantics).
        assert self._extract('SELECT * FROM public."MyTable"') == ["MyTable"]

    def test_no_tables(self):
        assert self._extract("SELECT 1") == []


class TestExtractTablesViaRegex:
    @staticmethod
    def _extract(sql: str):
        from src.jdbc.server import PGWireServer
        return PGWireServer._extract_tables_via_regex(sql)

    def test_simple_select(self):
        assert "users" in self._extract("SELECT * FROM users")

    def test_quoted_table(self):
        assert "MyModel" in self._extract('SELECT * FROM "MyModel"')

    def test_schema_qualified(self):
        assert "MyModel" in self._extract('SELECT * FROM public."MyModel"')

    def test_no_from_returns_empty(self):
        assert self._extract("SELECT 1") == []


class TestIsConstantSelectSqlglot:
    def test_select_1(self):
        from src.jdbc.server import _is_constant_select_sqlglot
        assert _is_constant_select_sqlglot("SELECT 1") is True

    def test_select_with_table(self):
        from src.jdbc.server import _is_constant_select_sqlglot
        assert _is_constant_select_sqlglot("SELECT * FROM users") is False
        # A WITH query hides a table only where its name is in scope and unqualified.
        for sql in (
            "WITH a AS (SELECT 1 AS n) SELECT n FROM users", "WITH a AS (SELECT n FROM users) SELECT n FROM a",
            "WITH a AS (SELECT n FROM a) SELECT n FROM a", "WITH a AS (SELECT 1 AS n) SELECT n FROM public.a",
        ):
            assert _is_constant_select_sqlglot(sql) is False

    def test_select_from_string_literal(self):
        """SELECT 'FROM' should be detected as constant (no real tables)."""
        from src.jdbc.server import _is_constant_select_sqlglot
        assert _is_constant_select_sqlglot("SELECT 'FROM' AS col") is True

    def test_malformed_sql(self):
        from src.jdbc.server import _is_constant_select_sqlglot
        assert _is_constant_select_sqlglot("NOT VALID SQL") is False


class TestTryConstantSelectFromLiteral:
    """Regression: SELECT 'FROM' AS col should be treated as constant."""
    def _make_server(self):
        from src.jdbc.server import PGWireServer
        return PGWireServer()

    def test_select_from_string_literal_is_constant(self):
        result = self._make_server()._try_constant_select("SELECT 'FROM' AS col")
        assert result is not None
